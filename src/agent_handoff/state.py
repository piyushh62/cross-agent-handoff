"""Handoff lifecycle state machine.

Every status change goes through :func:`assert_transition`. Storage applies
transitions with a compare-and-set on the previous status, so two processes
can never both move the same handoff out of the same state.
"""

from __future__ import annotations

from enum import StrEnum


class HandoffStatus(StrEnum):
    DRAFT = "DRAFT"
    CHECKPOINTED = "CHECKPOINTED"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    APPROVED = "APPROVED"
    DISPATCHED = "DISPATCHED"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"


S = HandoffStatus

TRANSITIONS: dict[HandoffStatus, frozenset[HandoffStatus]] = {
    S.DRAFT: frozenset({S.CHECKPOINTED, S.CANCELLED, S.FAILED}),
    # CHECKPOINTED -> CHECKPOINTED is not needed; a re-checkpoint goes
    # PENDING_APPROVAL -> CHECKPOINTED -> PENDING_APPROVAL.
    S.CHECKPOINTED: frozenset({S.PENDING_APPROVAL, S.CANCELLED, S.FAILED}),
    S.PENDING_APPROVAL: frozenset({S.APPROVED, S.REJECTED, S.CANCELLED, S.CHECKPOINTED, S.FAILED}),
    S.APPROVED: frozenset({S.DISPATCHED, S.CANCELLED, S.FAILED}),
    S.DISPATCHED: frozenset({S.ACKNOWLEDGED, S.CANCELLED, S.FAILED}),
    S.ACKNOWLEDGED: frozenset({S.IN_PROGRESS, S.CANCELLED, S.FAILED}),
    S.IN_PROGRESS: frozenset({S.COMPLETED, S.FAILED}),
    # A failed handoff can be sent back for a fresh approval (retry or a
    # different destination agent). It never skips approval.
    S.FAILED: frozenset({S.PENDING_APPROVAL, S.CANCELLED}),
    S.COMPLETED: frozenset(),
    S.REJECTED: frozenset(),
    S.CANCELLED: frozenset(),
}

TERMINAL: frozenset[HandoffStatus] = frozenset(s for s, nxt in TRANSITIONS.items() if not nxt)

# States in which the package has been released to a destination agent.
RELEASED: frozenset[HandoffStatus] = frozenset(
    {S.DISPATCHED, S.ACKNOWLEDGED, S.IN_PROGRESS, S.COMPLETED}
)

# States that may expire if nobody acts on them.
EXPIRABLE: frozenset[HandoffStatus] = frozenset(
    {S.DRAFT, S.CHECKPOINTED, S.PENDING_APPROVAL, S.APPROVED, S.DISPATCHED}
)


class InvalidTransition(Exception):
    def __init__(self, current: HandoffStatus, target: HandoffStatus):
        super().__init__(f"cannot move handoff from {current} to {target}")
        self.current = current
        self.target = target


def can_transition(current: HandoffStatus, target: HandoffStatus) -> bool:
    return target in TRANSITIONS[current]


def assert_transition(current: HandoffStatus, target: HandoffStatus) -> None:
    if not can_transition(current, target):
        raise InvalidTransition(current, target)
