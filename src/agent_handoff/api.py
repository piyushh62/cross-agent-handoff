"""Local HTTP API (FastAPI) for the developer UI.

Read endpoints are open on localhost. Developer decisions (approve, reject,
cancel, dispatch) require the ``X-Approval-Token`` header. That token is
generated per server process, shown only to the developer at startup, and
never written to disk, so an agent cannot find it in the project.

There is deliberately no endpoint that runs test commands or other shell
commands.
"""

from __future__ import annotations

import secrets
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .adapters import all_adapters
from .agents import UnknownAgent, resolve_agent
from .models import AuditEvent, CheckpointInput, DriftReport, HandoffPackage, HandoffSummary, HandoffTrigger
from .security import SecretLeakError
from .service import (
    DuplicateAcknowledgment,
    DuplicateExecution,
    HandoffConfig,
    HandoffError,
    HandoffService,
    WrongAgent,
)
from .state import HandoffStatus, InvalidTransition
from .storage import ConcurrentModification, NotFound, ProjectBusy


class CreateHandoffRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_agent: str
    session_id: str | None = None
    trigger: HandoffTrigger = HandoffTrigger.MANUAL
    idempotency_key: str | None = None
    input: CheckpointInput


class ApproveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    destination_agent: str
    continuation_instructions: str | None = None
    reviewed_revision: int = Field(description="Revision the developer reviewed; stale reviews are refused")
    dispatch: bool = True


class ReasonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str | None = None


class HandoffDetailResponse(BaseModel):
    summary: HandoffSummary
    package: HandoffPackage
    revisions: list[dict[str, Any]]
    approvals: list[dict[str, Any]]


def require_developer(request: Request, x_approval_token: Annotated[str | None, Header()] = None) -> str:
    expected: str = request.app.state.approval_token
    if not x_approval_token or not secrets.compare_digest(x_approval_token, expected):
        raise HTTPException(status_code=401, detail="developer approval token required")
    return "developer:ui"


Developer = Annotated[str, Depends(require_developer)]


def create_app(config: HandoffConfig, *, approval_token: str) -> FastAPI:
    if len(approval_token) < 16:
        raise ValueError("approval token too short")
    svc = HandoffService(config)
    app = FastAPI(title="Cross-Agent Handoff", version="0.1.0")
    app.state.service = svc
    app.state.approval_token = approval_token

    @app.exception_handler(NotFound)
    async def _nf(_, e: NotFound):
        return JSONResponse(status_code=404, content={"detail": str(e)})

    @app.exception_handler(WrongAgent)
    async def _wa(_, e: WrongAgent):
        return JSONResponse(status_code=403, content={"detail": str(e)})

    @app.exception_handler(SecretLeakError)
    async def _leak(_, e: SecretLeakError):
        return JSONResponse(status_code=422, content={"detail": str(e)})

    @app.exception_handler(UnknownAgent)
    async def _ua(_, e: UnknownAgent):
        return JSONResponse(status_code=422, content={"detail": str(e)})

    for exc in (HandoffError, InvalidTransition, ConcurrentModification, ProjectBusy, DuplicateAcknowledgment, DuplicateExecution):
        app.add_exception_handler(exc, lambda _, e: JSONResponse(status_code=409, content={"detail": str(e)}))

    # ------------------------------------------------------------------ #
    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "project": str(config.project_root)}

    @app.get("/api/agents")
    def agents() -> list[dict[str, Any]]:
        """Adapters with runtime-detected installation and capabilities."""
        return [a.detect().to_dict() for a in all_adapters()]

    @app.get("/api/project/status")
    def project_status() -> dict[str, Any]:
        return svc.project_status()

    @app.get("/api/handoffs", response_model=list[HandoffSummary])
    def list_handoffs(status: Annotated[list[HandoffStatus] | None, Query()] = None):
        return svc.list_handoffs(status)

    @app.post("/api/handoffs", response_model=HandoffSummary, status_code=201)
    def create(req: CreateHandoffRequest):
        source = resolve_agent(req.source_agent, req.session_id)
        return svc.create_handoff(
            req.input, source, req.trigger, actor=f"api:{source.agent}", idempotency_key=req.idempotency_key
        )

    @app.get("/api/handoffs/{handoff_id}", response_model=HandoffDetailResponse)
    def detail(handoff_id: str):
        d = svc.get_detail(svc.resolve_id(handoff_id))
        return HandoffDetailResponse(summary=d.summary, package=d.package, revisions=d.revisions, approvals=d.approvals)

    @app.get("/api/handoffs/{handoff_id}/events", response_model=list[AuditEvent])
    def events(handoff_id: str):
        return svc.events(svc.resolve_id(handoff_id))

    @app.get("/api/handoffs/{handoff_id}/verify", response_model=DriftReport)
    def verify(handoff_id: str):
        return svc.verify(svc.resolve_id(handoff_id))

    @app.post("/api/handoffs/{handoff_id}/approve", response_model=HandoffSummary)
    def approve(handoff_id: str, req: ApproveRequest, actor: Developer):
        hid = svc.resolve_id(handoff_id)
        s = svc.approve(
            hid,
            actor=actor,
            destination=resolve_agent(req.destination_agent),
            continuation_instructions=req.continuation_instructions,
            reviewed_revision=req.reviewed_revision,
        )
        if req.dispatch:
            svc.dispatch(hid, actor=actor)
            s = svc.get_summary(hid)
        return s

    @app.post("/api/handoffs/{handoff_id}/dispatch", response_model=HandoffSummary)
    def dispatch(handoff_id: str, actor: Developer):
        hid = svc.resolve_id(handoff_id)
        svc.dispatch(hid, actor=actor)
        return svc.get_summary(hid)

    @app.post("/api/handoffs/{handoff_id}/reject", response_model=HandoffSummary)
    def reject(handoff_id: str, req: ReasonRequest, actor: Developer):
        return svc.reject(svc.resolve_id(handoff_id), actor=actor, reason=req.reason)

    @app.post("/api/handoffs/{handoff_id}/reopen", response_model=HandoffSummary)
    def reopen(handoff_id: str, actor: Developer):
        return svc.reopen(svc.resolve_id(handoff_id), actor=actor)

    @app.post("/api/handoffs/{handoff_id}/fail", response_model=HandoffSummary)
    def fail(handoff_id: str, req: ReasonRequest, actor: Developer):
        return svc.fail(svc.resolve_id(handoff_id), actor=actor, reason=req.reason or "marked failed by developer")

    @app.post("/api/handoffs/{handoff_id}/cancel", response_model=HandoffSummary)
    def cancel(handoff_id: str, req: ReasonRequest, actor: Developer):
        return svc.cancel(svc.resolve_id(handoff_id), actor=actor, reason=req.reason)

    return app
