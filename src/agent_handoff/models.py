"""Pydantic schemas for checkpoints and handoff packages.

``CheckpointInput`` is what a source agent (or the developer) *claims* about
the task. ``HandoffPackage`` is what the system produces after validating
those claims against the real workspace, redacting secrets, and recording
provenance for every piece of information.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .state import HandoffStatus

PACKAGE_SCHEMA_VERSION = 1


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# --------------------------------------------------------------------------- #
# Shared vocabulary
# --------------------------------------------------------------------------- #


class AgentRef(_Model):
    provider: str = Field(min_length=1, description="e.g. 'anthropic', 'openai'")
    agent: str = Field(min_length=1, description="e.g. 'claude-code', 'codex'")
    session_id: str | None = None


class HandoffTrigger(StrEnum):
    """Why a handoff was started. Kept distinct so nothing claims a usage
    limit was hit unless a provider actually reported one."""

    USAGE_LIMIT = "usage_limit"  # provider-reported limit event
    POSSIBLE_USAGE_EXHAUSTION = "possible_usage_exhaustion"  # heuristic, unconfirmed
    SESSION_INTERRUPTED = "session_interrupted"
    SESSION_RECOVERY = "session_recovery"
    AGENT_SWITCH = "agent_switch"
    MANUAL = "manual"


class TaskState(StrEnum):
    IN_PROGRESS = "in_progress"
    INTERRUPTED = "interrupted"
    BLOCKED = "blocked"
    READY_FOR_REVIEW = "ready_for_review"


class Provenance(StrEnum):
    VERIFIED = "verified"  # confirmed from the workspace by the system
    REPORTED = "reported"  # stated by the source agent, not checkable
    CONTRADICTED = "contradicted"  # stated by the agent but the workspace disagrees


# --------------------------------------------------------------------------- #
# Source-agent input
# --------------------------------------------------------------------------- #


class TaskItem(_Model):
    description: str = Field(min_length=1)
    notes: str | None = None


class Decision(_Model):
    summary: str = Field(min_length=1)
    rationale: str | None = None


class KnownIssue(_Model):
    description: str = Field(min_length=1)
    error_excerpt: str | None = None
    attempted_fixes: list[str] = Field(default_factory=list)
    resolved: bool = False


TestOutcome = Literal["passed", "failed", "error", "not_run"]


class ReportedTestResult(_Model):
    __test__ = False  # not a pytest test class
    command: str = Field(min_length=1)
    outcome: TestOutcome
    summary: str | None = None


class CheckpointInput(_Model):
    """What the source agent or the developer reports about the task."""

    objective: str = Field(min_length=1)
    original_instructions: str | None = None
    summary: str = ""
    status: TaskState = TaskState.INTERRUPTED
    completed_tasks: list[TaskItem] = Field(default_factory=list)
    pending_tasks: list[TaskItem] = Field(default_factory=list)
    current_task: TaskItem | None = None
    decisions: list[Decision] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    known_issues: list[KnownIssue] = Field(default_factory=list)
    test_results: list[ReportedTestResult] = Field(default_factory=list)
    dependencies: list[str] = Field(
        default_factory=list, description="Dependencies added/required, e.g. 'httpx>=0.27'"
    )
    next_steps: list[str] = Field(default_factory=list)
    files_touched: list[str] = Field(
        default_factory=list,
        description="Paths the agent believes it created or modified; checked against git.",
    )

    @field_validator("completed_tasks", "pending_tasks", mode="before")
    @classmethod
    def _coerce_task_strings(cls, v: object) -> object:
        # Agents often emit plain strings; accept them.
        if isinstance(v, list):
            return [{"description": i} if isinstance(i, str) else i for i in v]
        return v

    @field_validator("current_task", mode="before")
    @classmethod
    def _coerce_current(cls, v: object) -> object:
        return {"description": v} if isinstance(v, str) else v

    @field_validator("decisions", mode="before")
    @classmethod
    def _coerce_decisions(cls, v: object) -> object:
        if isinstance(v, list):
            return [{"summary": i} if isinstance(i, str) else i for i in v]
        return v

    @field_validator("known_issues", mode="before")
    @classmethod
    def _coerce_issues(cls, v: object) -> object:
        if isinstance(v, list):
            return [{"description": i} if isinstance(i, str) else i for i in v]
        return v


# --------------------------------------------------------------------------- #
# Workspace snapshot
# --------------------------------------------------------------------------- #

ChangeType = Literal["modified", "added", "deleted", "renamed", "untracked", "conflicted"]


class FileChange(_Model):
    path: str
    change_type: ChangeType
    original_path: str | None = None  # for renames
    sha256: str | None = Field(default=None, description="Working-tree content hash; None if deleted")
    provenance: Provenance = Provenance.VERIFIED
    sensitive: bool = Field(default=False, description="Content excluded from diffs")


class DiffReference(_Model):
    path: str = Field(description="Path relative to the handoff store directory")
    sha256: str
    size_bytes: int
    truncated: bool = False
    excluded_files: list[str] = Field(default_factory=list)


class WorkspaceSnapshot(_Model):
    working_directory: str
    is_git_repo: bool
    git_branch: str | None = None
    head_commit: str | None = None
    changes: list[FileChange] = Field(default_factory=list)
    git_diff_reference: DiffReference | None = None
    captured_at: datetime

    @property
    def modified_files(self) -> list[FileChange]:
        return [c for c in self.changes if c.change_type in ("modified", "renamed", "conflicted")]

    @property
    def created_files(self) -> list[FileChange]:
        return [c for c in self.changes if c.change_type in ("added", "untracked")]

    @property
    def deleted_files(self) -> list[FileChange]:
        return [c for c in self.changes if c.change_type == "deleted"]


# --------------------------------------------------------------------------- #
# Package
# --------------------------------------------------------------------------- #


class TestResult(_Model):
    __test__ = False  # not a pytest test class
    command: str
    outcome: TestOutcome
    summary: str | None = None
    source: Literal["reported", "executed"]
    exit_code: int | None = None
    output_tail: str | None = None
    ran_at: datetime | None = None


class Finding(_Model):
    code: str
    severity: Literal["info", "warning", "error"]
    message: str


class SecurityReport(_Model):
    redaction_count: int = 0
    redactions_by_kind: dict[str, int] = Field(default_factory=dict)
    excluded_files: list[str] = Field(default_factory=list)


class TaskSection(_Model):
    objective: str
    original_instructions: str | None = None
    summary: str
    status: TaskState


class ProgressSection(_Model):
    completed_tasks: list[TaskItem] = Field(default_factory=list)
    pending_tasks: list[TaskItem] = Field(default_factory=list)
    current_task: TaskItem | None = None


class HandoffPackage(_Model):
    """Self-contained, versioned, secret-free description of a task in flight."""

    version: int = PACKAGE_SCHEMA_VERSION
    handoff_id: str
    project_id: str
    checkpoint_revision: int = 1
    trigger: HandoffTrigger
    source_agent: AgentRef
    destination_agent: AgentRef | None = None
    continuation_instructions: str | None = Field(
        default=None, description="Developer-written instructions added at approval time"
    )
    task: TaskSection
    progress: ProgressSection
    workspace: WorkspaceSnapshot
    decisions: list[Decision] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    known_issues: list[KnownIssue] = Field(default_factory=list)
    test_results: list[TestResult] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    next_steps: list[str] = Field(default_factory=list)
    validation: list[Finding] = Field(default_factory=list)
    security: SecurityReport = Field(default_factory=SecurityReport)
    created_at: datetime
    expires_at: datetime | None = None


# --------------------------------------------------------------------------- #
# Read models returned by the service / API
# --------------------------------------------------------------------------- #


class HandoffSummary(_Model):
    handoff_id: str
    project_id: str
    status: HandoffStatus
    trigger: HandoffTrigger
    source_agent: AgentRef
    destination_agent: AgentRef | None
    objective: str
    checkpoint_revision: int
    created_at: datetime
    updated_at: datetime
    expires_at: datetime | None
    status_reason: str | None = None
    acknowledged_by: dict | None = None
    claimed_by: dict | None = None
    delivery_attempts: int = 0
    ack_deadline: datetime | None = None


class AuditEvent(_Model):
    id: int
    handoff_id: str
    at: datetime
    actor: str
    kind: str
    from_status: HandoffStatus | None = None
    to_status: HandoffStatus | None = None
    detail: dict = Field(default_factory=dict)


class DriftReport(_Model):
    """Differences between the checkpointed workspace and the live one."""

    clean: bool
    head_changed: bool = False
    checkpoint_head: str | None = None
    current_head: str | None = None
    branch_changed: bool = False
    checkpoint_branch: str | None = None
    current_branch: str | None = None
    changed_since_checkpoint: list[str] = Field(default_factory=list)
    new_changes: list[str] = Field(default_factory=list)
    no_longer_changed: list[str] = Field(default_factory=list)
    messages: list[str] = Field(default_factory=list)
