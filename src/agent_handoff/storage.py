"""Durable storage for handoffs, checkpoints, approvals and the audit log.

SQLite (WAL mode) by default so a single developer machine needs no services;
any SQLAlchemy URL (e.g. PostgreSQL) works via ``AGENT_HANDOFF_DATABASE_URL``.

Status changes use compare-and-set (``UPDATE ... WHERE status = :expected``)
inside the same transaction that writes the audit event, so concurrent
processes cannot both win the same transition.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    TypeDecorator,
    UniqueConstraint,
    create_engine,
    delete,
    event,
    insert,
    select,
    update,
)
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError

from .state import TERMINAL, HandoffStatus, assert_transition

S = HandoffStatus

# Approval takes the project lock; any of these releases it.
LOCK_RELEASING = frozenset({S.COMPLETED, S.FAILED, S.CANCELLED, S.REJECTED})


class UTCDateTime(TypeDecorator):
    """Store naive UTC, always return aware UTC (SQLite drops tzinfo)."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetimes are not allowed")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        return None if value is None else value.replace(tzinfo=UTC)


metadata = MetaData()

handoffs = Table(
    "handoffs",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("project_id", String(64), nullable=False, index=True),
    Column("status", String(32), nullable=False, index=True),
    Column("status_reason", Text),
    Column("trigger", String(48), nullable=False),
    Column("source_agent", JSON, nullable=False),
    Column("destination_agent", JSON),
    Column("objective", Text, nullable=False),
    Column("checkpoint_revision", Integer, nullable=False, default=0),
    Column("idempotency_key", String(128), unique=True),
    Column("acknowledged_by", JSON),
    Column("claimed_by", JSON),
    Column("delivery_attempts", Integer, nullable=False, default=0),
    Column("ack_deadline", UTCDateTime),
    Column("row_version", Integer, nullable=False, default=1),
    Column("created_at", UTCDateTime, nullable=False),
    Column("updated_at", UTCDateTime, nullable=False),
    Column("expires_at", UTCDateTime),
)

checkpoints = Table(
    "checkpoints",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("handoff_id", String(64), ForeignKey("handoffs.id"), nullable=False, index=True),
    Column("revision", Integer, nullable=False),
    Column("package_json", Text, nullable=False),
    Column("package_sha256", String(64), nullable=False),
    Column("created_at", UTCDateTime, nullable=False),
    UniqueConstraint("handoff_id", "revision", name="uq_checkpoint_revision"),
)

approvals = Table(
    "approvals",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("handoff_id", String(64), ForeignKey("handoffs.id"), nullable=False, index=True),
    Column("checkpoint_revision", Integer, nullable=False),
    Column("decision", String(16), nullable=False),  # approved | rejected
    Column("actor", String(128), nullable=False),
    Column("destination_agent", JSON),
    Column("package_sha256", String(64)),
    Column("package_json", Text),  # exact package released on approval
    Column("note", Text),
    Column("at", UTCDateTime, nullable=False),
)

events = Table(
    "events",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("handoff_id", String(64), ForeignKey("handoffs.id"), nullable=False, index=True),
    Column("at", UTCDateTime, nullable=False),
    Column("actor", String(128), nullable=False),
    Column("kind", String(48), nullable=False),
    Column("from_status", String(32)),
    Column("to_status", String(32)),
    Column("detail", JSON, nullable=False, default=dict),
)


# At most one approved-and-unfinished handoff per project, so two agents are
# never directed to work on the same project at the same time.
project_locks = Table(
    "project_locks",
    metadata,
    Column("project_id", String(64), primary_key=True),
    Column("handoff_id", String(64), ForeignKey("handoffs.id"), nullable=False, unique=True),
    Column("agent", String(64), nullable=False),
    Column("acquired_at", UTCDateTime, nullable=False),
)


# --- Phase 3: usage monitoring ------------------------------------------------
usage_events = Table(
    "usage_events",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("project_id", String(64), nullable=False, index=True),
    Column("at", UTCDateTime, nullable=False),
    Column("agent", String(64), nullable=False),
    Column("session_id", String(128)),
    Column("signal", String(32), nullable=False),
    Column("reliability", String(32), nullable=False),
    Column("source", String(64), nullable=False),
    Column("summary", Text, nullable=False),
    Column("detail", JSON, nullable=False, default=dict),
    Column("handoff_id", String(64)),
    Column("action", String(64)),  # what the system did about it
    Column("dedupe_key", String(255), unique=True),
)

# Latest documented usage level per agent and window (e.g. Claude's 5-hour window).
usage_levels = Table(
    "usage_levels",
    metadata,
    Column("project_id", String(64), primary_key=True),
    Column("agent", String(64), primary_key=True),
    Column("window", String(32), primary_key=True),
    Column("used_percentage", Float, nullable=False),
    Column("resets_at", UTCDateTime),
    Column("session_id", String(128)),
    Column("updated_at", UTCDateTime, nullable=False),
)

# What an automatic checkpoint can rely on when the agent itself can no
# longer write one: the session's prompts and the agent's last message.
session_context = Table(
    "session_context",
    metadata,
    Column("project_id", String(64), primary_key=True),
    Column("agent", String(64), primary_key=True),
    Column("session_id", String(128), primary_key=True),
    Column("first_prompt", Text),
    Column("last_prompt", Text),
    Column("last_agent_message", Text),
    Column("updated_at", UTCDateTime, nullable=False),
)


class NotFound(LookupError):
    pass


class DuplicateIdempotencyKey(RuntimeError):
    pass


class ProjectBusy(RuntimeError):
    """Another handoff currently owns this project."""

    def __init__(self, project_id: str, owner_handoff: str, owner_agent: str, owner_status: str):
        super().__init__(
            f"project is already handed off to {owner_agent} (handoff {owner_handoff[:12]}, {owner_status}); "
            "finish, cancel or fail that handoff first"
        )
        self.owner_handoff = owner_handoff
        self.owner_agent = owner_agent
        self.owner_status = owner_status


class ConcurrentModification(RuntimeError):
    """Another process changed the handoff between read and write."""


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _utcnow() -> datetime:
    return datetime.now(UTC)


class UsageStoreMixin:
    """Usage-monitoring persistence (kept separate for readability)."""

    engine: Engine

    def add_usage_event(self, conn: Connection, **row: Any) -> int | None:
        """Insert; returns None if an event with the same dedupe_key exists."""
        key = row.get("dedupe_key")
        if key and conn.execute(select(usage_events.c.id).where(usage_events.c.dedupe_key == key)).first():
            return None
        res = conn.execute(insert(usage_events).values(at=row.pop("at", None) or _utcnow(), **row))
        return int(res.inserted_primary_key[0])

    def set_usage_event_outcome(self, conn: Connection, event_id: int, action: str, handoff_id: str | None) -> None:
        conn.execute(update(usage_events).where(usage_events.c.id == event_id).values(action=action, handoff_id=handoff_id))

    def has_usage_event(self, conn: Connection, dedupe_key: str) -> bool:
        return conn.execute(select(usage_events.c.id).where(usage_events.c.dedupe_key == dedupe_key)).first() is not None

    def list_usage_events(self, conn: Connection, project_id: str, limit: int = 50) -> list[dict[str, Any]]:
        q = (
            select(usage_events)
            .where(usage_events.c.project_id == project_id)
            .order_by(usage_events.c.id.desc())
            .limit(limit)
        )
        return [dict(r) for r in conn.execute(q).mappings().all()]

    def upsert_usage_level(self, conn: Connection, project_id: str, **lv: Any) -> None:
        key = (usage_levels.c.project_id == project_id) & (usage_levels.c.agent == lv["agent"]) & (
            usage_levels.c.window == lv["window"]
        )
        values = dict(
            used_percentage=lv["used_percentage"], resets_at=lv.get("resets_at"), session_id=lv.get("session_id"), updated_at=_utcnow()
        )
        if conn.execute(update(usage_levels).where(key).values(**values)).rowcount == 0:
            conn.execute(insert(usage_levels).values(project_id=project_id, agent=lv["agent"], window=lv["window"], **values))

    def list_usage_levels(self, conn: Connection, project_id: str) -> list[dict[str, Any]]:
        q = select(usage_levels).where(usage_levels.c.project_id == project_id).order_by(usage_levels.c.agent, usage_levels.c.window)
        return [dict(r) for r in conn.execute(q).mappings().all()]

    def update_session_context(self, conn: Connection, project_id: str, agent: str, session_id: str, **fields: Any) -> None:
        key = (
            (session_context.c.project_id == project_id)
            & (session_context.c.agent == agent)
            & (session_context.c.session_id == session_id)
        )
        existing = conn.execute(select(session_context).where(key)).mappings().first()
        if existing is None:
            if "last_prompt" in fields and "first_prompt" not in fields:
                fields["first_prompt"] = fields["last_prompt"]
            conn.execute(
                insert(session_context).values(project_id=project_id, agent=agent, session_id=session_id, updated_at=_utcnow(), **fields)
            )
        else:
            if "last_prompt" in fields and not existing["first_prompt"]:
                fields["first_prompt"] = fields["last_prompt"]
            conn.execute(update(session_context).where(key).values(updated_at=_utcnow(), **fields))

    def get_session_context(self, conn: Connection, project_id: str, agent: str, session_id: str | None) -> dict[str, Any] | None:
        q = select(session_context).where(session_context.c.project_id == project_id, session_context.c.agent == agent)
        if session_id:
            q = q.where(session_context.c.session_id == session_id)
        r = conn.execute(q.order_by(session_context.c.updated_at.desc())).mappings().first()
        return dict(r) if r else None


class Store(UsageStoreMixin):
    def __init__(self, url: str):
        self.url = url
        kwargs: dict[str, Any] = {"future": True}
        if url.startswith("sqlite"):
            kwargs["connect_args"] = {"timeout": 30, "check_same_thread": False}
        self.engine: Engine = create_engine(url, **kwargs)
        if url.startswith("sqlite"):
            event.listen(self.engine, "connect", _sqlite_pragmas)
        self._create_schema()

    def _create_schema(self) -> None:
        """Create tables and apply migrations. Several processes (an agent's
        hook, the MCP server, the CLI) may open a new store at the same
        moment; losing that race ("already exists") is retried, not fatal."""
        for attempt in range(5):
            try:
                metadata.create_all(self.engine)
                self._migrate()
                return
            except (OperationalError, IntegrityError, ProgrammingError) as e:
                # SQLite: "table ... already exists" / "database is locked".
                # PostgreSQL: "relation ... already exists", or a duplicate
                # key in pg_type when two CREATE TABLEs race.
                msg = str(e).lower()
                benign = ("already exists", "duplicate column", "locked", "pg_type")
                if attempt == 4 or not any(b in msg for b in benign):
                    raise
                time.sleep(0.05 * (attempt + 1))

    def _migrate(self) -> None:
        """Additive migrations for stores created by older versions."""
        from sqlalchemy import inspect, text

        cols = {c["name"] for c in inspect(self.engine).get_columns("handoffs")}
        with self.engine.begin() as conn:
            if "ack_deadline" not in cols:  # added in Phase 2
                conn.execute(text("ALTER TABLE handoffs ADD COLUMN ack_deadline TIMESTAMP"))

    def dispose(self) -> None:
        self.engine.dispose()

    @contextmanager
    def tx(self) -> Iterator[Connection]:
        with self.engine.begin() as conn:
            yield conn

    # ------------------------------------------------------------------ #
    # Handoffs
    # ------------------------------------------------------------------ #
    def insert_handoff(self, conn: Connection, row: Mapping[str, Any]) -> None:
        """Insert a handoff. A duplicate idempotency key raises
        :class:`DuplicateIdempotencyKey`; the enclosing transaction is then
        aborted and the caller should read the existing row in a new one."""
        try:
            conn.execute(insert(handoffs).values(**row))
        except IntegrityError as e:
            msg = str(e.orig).lower()
            if row.get("idempotency_key") and ("idempotency_key" in msg or "unique" in msg):
                raise DuplicateIdempotencyKey(row["idempotency_key"]) from e
            raise

    def get(self, conn: Connection, handoff_id: str) -> dict[str, Any]:
        r = conn.execute(select(handoffs).where(handoffs.c.id == handoff_id)).mappings().first()
        if r is None:
            raise NotFound(f"handoff {handoff_id} not found")
        return dict(r)

    def find_by_prefix(self, conn: Connection, prefix: str) -> list[str]:
        rows = conn.execute(select(handoffs.c.id).where(handoffs.c.id.startswith(prefix))).scalars().all()
        return list(rows)

    def get_by_idempotency_key(self, conn: Connection, key: str) -> dict[str, Any] | None:
        r = conn.execute(select(handoffs).where(handoffs.c.idempotency_key == key)).mappings().first()
        return dict(r) if r else None

    def list(
        self,
        conn: Connection,
        project_id: str | None = None,
        statuses: Iterable[HandoffStatus] | None = None,
    ) -> list[dict[str, Any]]:
        q = select(handoffs).order_by(handoffs.c.created_at.desc())
        if project_id:
            q = q.where(handoffs.c.project_id == project_id)
        if statuses is not None:
            q = q.where(handoffs.c.status.in_([str(s) for s in statuses]))
        return [dict(r) for r in conn.execute(q).mappings().all()]

    def transition(
        self,
        conn: Connection,
        handoff_id: str,
        expected: HandoffStatus,
        target: HandoffStatus,
        *,
        actor: str,
        kind: str = "status_change",
        detail: Mapping[str, Any] | None = None,
        values: Mapping[str, Any] | None = None,
        reason: str | None = None,
    ) -> None:
        assert_transition(expected, target)
        now = _utcnow()
        if target == S.APPROVED:
            agent = (values or {}).get("destination_agent", {}).get("agent", "?")
            self._acquire_lock(conn, handoff_id, agent, now)
        res = conn.execute(
            update(handoffs)
            .where(handoffs.c.id == handoff_id, handoffs.c.status == str(expected))
            .values(
                status=str(target),
                status_reason=reason,
                updated_at=now,
                row_version=handoffs.c.row_version + 1,
                **(values or {}),
            )
        )
        if res.rowcount != 1:
            current = self.get(conn, handoff_id)["status"]
            raise ConcurrentModification(
                f"handoff {handoff_id} is {current}, expected {expected} (changed by another process?)"
            )
        if target in LOCK_RELEASING:
            conn.execute(delete(project_locks).where(project_locks.c.handoff_id == handoff_id))
        self.add_event(conn, handoff_id, actor, kind, expected, target, dict(detail or {}), at=now)

    # ------------------------------------------------------------------ #
    # Project lock
    # ------------------------------------------------------------------ #
    def _acquire_lock(self, conn: Connection, handoff_id: str, agent: str, now: datetime) -> None:
        project_id = self.get(conn, handoff_id)["project_id"]
        held = self.get_lock(conn, project_id)
        if held and held["handoff_id"] != handoff_id:
            owner = conn.execute(select(handoffs.c.status).where(handoffs.c.id == held["handoff_id"])).scalar()
            if owner is None or S(owner) in TERMINAL or S(owner) == S.FAILED:
                # Stale lock (e.g. process died mid-release): reclaim it.
                conn.execute(delete(project_locks).where(project_locks.c.project_id == project_id))
            else:
                raise ProjectBusy(project_id, held["handoff_id"], held["agent"], owner)
        elif held:
            return
        try:
            conn.execute(
                insert(project_locks).values(project_id=project_id, handoff_id=handoff_id, agent=agent, acquired_at=now)
            )
        except IntegrityError as e:  # lost a race with another approval
            raise ProjectBusy(project_id, "?", "another agent", "APPROVED") from e

    def get_lock(self, conn: Connection, project_id: str) -> dict[str, Any] | None:
        r = conn.execute(select(project_locks).where(project_locks.c.project_id == project_id)).mappings().first()
        return dict(r) if r else None

    def update_fields(
        self, conn: Connection, handoff_id: str, expected: HandoffStatus, values: Mapping[str, Any]
    ) -> None:
        res = conn.execute(
            update(handoffs)
            .where(handoffs.c.id == handoff_id, handoffs.c.status == str(expected))
            .values(updated_at=_utcnow(), row_version=handoffs.c.row_version + 1, **values)
        )
        if res.rowcount != 1:
            raise ConcurrentModification(f"handoff {handoff_id} is no longer {expected}")

    # ------------------------------------------------------------------ #
    # Checkpoints
    # ------------------------------------------------------------------ #
    def add_checkpoint(self, conn: Connection, handoff_id: str, revision: int, package_json: str) -> str:
        digest = sha256_text(package_json)
        conn.execute(
            insert(checkpoints).values(
                handoff_id=handoff_id,
                revision=revision,
                package_json=package_json,
                package_sha256=digest,
                created_at=_utcnow(),
            )
        )
        return digest

    def get_checkpoint(self, conn: Connection, handoff_id: str, revision: int | None = None) -> dict[str, Any]:
        q = select(checkpoints).where(checkpoints.c.handoff_id == handoff_id)
        q = q.where(checkpoints.c.revision == revision) if revision else q.order_by(checkpoints.c.revision.desc())
        r = conn.execute(q).mappings().first()
        if r is None:
            raise NotFound(f"no checkpoint for handoff {handoff_id}")
        return dict(r)

    def list_checkpoints(self, conn: Connection, handoff_id: str) -> list[dict[str, Any]]:
        q = (
            select(checkpoints.c.revision, checkpoints.c.package_sha256, checkpoints.c.created_at)
            .where(checkpoints.c.handoff_id == handoff_id)
            .order_by(checkpoints.c.revision)
        )
        return [dict(r) for r in conn.execute(q).mappings().all()]

    # ------------------------------------------------------------------ #
    # Approvals & events
    # ------------------------------------------------------------------ #
    def add_approval(self, conn: Connection, **values: Any) -> None:
        conn.execute(insert(approvals).values(at=_utcnow(), **values))

    def list_approvals(self, conn: Connection, handoff_id: str) -> list[dict[str, Any]]:
        q = select(approvals).where(approvals.c.handoff_id == handoff_id).order_by(approvals.c.id)
        return [dict(r) for r in conn.execute(q).mappings().all()]

    def add_event(
        self,
        conn: Connection,
        handoff_id: str,
        actor: str,
        kind: str,
        from_status: HandoffStatus | None = None,
        to_status: HandoffStatus | None = None,
        detail: dict[str, Any] | None = None,
        at: datetime | None = None,
    ) -> None:
        conn.execute(
            insert(events).values(
                handoff_id=handoff_id,
                at=at or _utcnow(),
                actor=actor,
                kind=kind,
                from_status=str(from_status) if from_status else None,
                to_status=str(to_status) if to_status else None,
                detail=detail or {},
            )
        )

    def list_events(self, conn: Connection, handoff_id: str) -> list[dict[str, Any]]:
        q = select(events).where(events.c.handoff_id == handoff_id).order_by(events.c.id)
        return [dict(r) for r in conn.execute(q).mappings().all()]


def _sqlite_pragmas(dbapi_conn: Any, _record: Any) -> None:
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA busy_timeout=30000")
    cur.execute("PRAGMA foreign_keys=ON")
    cur.close()
