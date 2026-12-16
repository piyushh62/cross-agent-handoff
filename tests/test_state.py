import pytest

from agent_handoff.state import TERMINAL, TRANSITIONS, HandoffStatus as S, InvalidTransition, assert_transition


def test_all_statuses_have_transitions_defined():
    assert set(TRANSITIONS) == set(S)


def test_terminal_states():
    assert TERMINAL == {S.COMPLETED, S.REJECTED, S.CANCELLED}


def test_no_path_to_dispatch_without_approval():
    # The only way into DISPATCHED is from APPROVED, and the only way into
    # APPROVED is from PENDING_APPROVAL.
    into_dispatched = {s for s, nxt in TRANSITIONS.items() if S.DISPATCHED in nxt}
    into_approved = {s for s, nxt in TRANSITIONS.items() if S.APPROVED in nxt}
    assert into_dispatched == {S.APPROVED}
    assert into_approved == {S.PENDING_APPROVAL}


def test_failed_returns_through_approval():
    assert TRANSITIONS[S.FAILED] == {S.PENDING_APPROVAL, S.CANCELLED}


def test_invalid_transition_raises():
    with pytest.raises(InvalidTransition):
        assert_transition(S.PENDING_APPROVAL, S.DISPATCHED)
    with pytest.raises(InvalidTransition):
        assert_transition(S.COMPLETED, S.IN_PROGRESS)
