"""Local HTTP API (FastAPI) for the developer UI.

Read endpoints are open on localhost. Developer decisions (approve, reject,
cancel, dispatch) require the ``X-Approval-Token`` header. That token is
generated per server process, shown only to the developer at startup, and
never written to disk, so an agent cannot find it in the project.

There is deliberately no endpoint that runs test commands, launches agents
or runs other shell commands.

Requests must carry a localhost ``Host`` header (DNS-rebinding protection),
and the built web UI (``frontend/`` -> ``webui/``) is served at ``/``.
"""

from __future__ import annotations

import secrets
import time
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from .adapters import all_adapters, default_server_argv, get_adapter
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


WEBUI_DIR = Path(__file__).parent / "webui"
LOCAL_HOSTS = ["127.0.0.1", "localhost", "::1", "[::1]", "testserver"]
AGENT_CACHE_SECONDS = 30


def create_app(
    config: HandoffConfig,
    *,
    approval_token: str,
    allowed_hosts: list[str] | None = None,
    webui_dir: Path | None = WEBUI_DIR,
) -> FastAPI:
    if len(approval_token) < 16:
        raise ValueError("approval token too short")
    svc = HandoffService(config)
    app = FastAPI(title="Cross-Agent Handoff", version="0.1.0")
    app.state.service = svc
    app.state.approval_token = approval_token
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts or LOCAL_HOSTS)
    agent_cache: dict[str, Any] = {"at": 0.0, "data": None}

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
    def agents(refresh: bool = False) -> list[dict[str, Any]]:
        """Adapters with runtime-detected installation and capabilities
        (detection runs `<cli> --version`, so results are cached briefly)."""
        if refresh or agent_cache["data"] is None or time.monotonic() - agent_cache["at"] > AGENT_CACHE_SECONDS:
            agent_cache["data"] = [a.detect().to_dict() for a in all_adapters()]
            agent_cache["at"] = time.monotonic()
        return agent_cache["data"]

    @app.get("/api/agents/{agent}/setup")
    def agent_setup(agent: str) -> dict[str, Any]:
        adapter = get_adapter(agent)
        if adapter is None:
            raise UnknownAgent(f"unknown agent '{agent}'")
        s = adapter.setup(default_server_argv(str(config.project_root), adapter.agent))
        return {
            "agent": s.agent,
            "mcp_command": s.mcp_command,
            "mcp_config_snippet": s.mcp_config_snippet,
            "guard_snippet": s.guard_snippet,
            "notes": s.notes,
            "resume_prompt_example": adapter.resume_prompt("<handoff_id>"),
        }

    @app.get("/api/auth/check")
    def auth_check(actor: Developer) -> dict[str, bool]:
        return {"ok": True}

    @app.get("/api/project/status")
    def project_status() -> dict[str, Any]:
        return svc.project_status()

    @app.get("/api/usage")
    def usage(limit: int = 50) -> dict[str, Any]:
        from .usage import UsageMonitor

        return UsageMonitor(svc).summary(max(1, min(limit, 200)))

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

    @app.get("/api/handoffs/{handoff_id}/diff", response_class=PlainTextResponse)
    def diff(handoff_id: str):
        text = svc.diff_text(svc.resolve_id(handoff_id))
        return PlainTextResponse(text or "", status_code=200 if text is not None else 204)

    @app.get("/api/handoffs/{handoff_id}/resume-prompt")
    def resume_prompt(handoff_id: str) -> dict[str, str | None]:
        hid = svc.resolve_id(handoff_id)
        dest = svc.get_summary(hid).destination_agent
        adapter = get_adapter(dest.agent) if dest else None
        return {"agent": dest.agent if dest else None, "prompt": adapter.resume_prompt(hid) if adapter else None}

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

    @app.get("/api/{rest:path}", include_in_schema=False)
    def api_not_found(rest: str):
        raise HTTPException(status_code=404, detail="no such API endpoint")

    if webui_dir is not None and (webui_dir / "index.html").exists():
        app.mount("/", StaticFiles(directory=webui_dir, html=True), name="webui")
    else:

        @app.get("/", include_in_schema=False, response_class=HTMLResponse)
        def no_ui() -> str:
            return (
                "<h1>Cross-Agent Handoff API</h1><p>The web UI has not been built. Run "
                "<code>npm install &amp;&amp; npm run build</code> in <code>frontend/</code>, then restart "
                "<code>handoff serve</code>. API docs: <a href='/docs'>/docs</a></p>"
            )

    return app
