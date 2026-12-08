"""Unit tests for the run and stage state machines: every pair of states is checked."""

import itertools

import pytest

from review_agent.runs.states import (
    ACTIVE_RUN_STATUSES,
    TERMINAL_RUN_STATUSES,
    InvalidTransitionError,
    RunStatus,
    StageStatus,
    can_transition_run,
    can_transition_stage,
    check_run_transition,
    check_stage_transition,
)

ALLOWED_RUN_MOVES = {
    (RunStatus.QUEUED, RunStatus.RUNNING),
    (RunStatus.QUEUED, RunStatus.CANCELLED),
    (RunStatus.QUEUED, RunStatus.SUPERSEDED),
    (RunStatus.RUNNING, RunStatus.COMPLETED),
    (RunStatus.RUNNING, RunStatus.FAILED),
    (RunStatus.RUNNING, RunStatus.CANCELLED),
    (RunStatus.RUNNING, RunStatus.SUPERSEDED),
}

ALLOWED_STAGE_MOVES = {
    (StageStatus.PENDING, StageStatus.RUNNING),
    (StageStatus.PENDING, StageStatus.SKIPPED),
    (StageStatus.RUNNING, StageStatus.RUNNING),  # re-run after a crashed worker
    (StageStatus.RUNNING, StageStatus.SUCCEEDED),
    (StageStatus.RUNNING, StageStatus.FAILED),
    (StageStatus.FAILED, StageStatus.RUNNING),  # retry
}


@pytest.mark.parametrize(("current", "target"), list(itertools.product(RunStatus, RunStatus)))
def test_run_transitions_match_the_documented_table(current: RunStatus, target: RunStatus) -> None:
    allowed = (current, target) in ALLOWED_RUN_MOVES

    assert can_transition_run(current, target) is allowed
    if allowed:
        check_run_transition(current, target)
    else:
        with pytest.raises(InvalidTransitionError):
            check_run_transition(current, target)


@pytest.mark.parametrize(("current", "target"), list(itertools.product(StageStatus, StageStatus)))
def test_stage_transitions_match_the_documented_table(
    current: StageStatus, target: StageStatus
) -> None:
    allowed = (current, target) in ALLOWED_STAGE_MOVES

    assert can_transition_stage(current, target) is allowed
    if not allowed:
        with pytest.raises(InvalidTransitionError):
            check_stage_transition(current, target)


def test_terminal_runs_can_never_move_again() -> None:
    for terminal, target in itertools.product(TERMINAL_RUN_STATUSES, RunStatus):
        assert not can_transition_run(terminal, target)


def test_a_running_run_cannot_go_back_to_queued() -> None:
    # A crashed worker's run stays RUNNING and is resumed via its expired lease.
    assert not can_transition_run(RunStatus.RUNNING, RunStatus.QUEUED)


def test_active_and_terminal_statuses_partition_all_statuses() -> None:
    assert set(RunStatus) == ACTIVE_RUN_STATUSES | TERMINAL_RUN_STATUSES
    assert not ACTIVE_RUN_STATUSES & TERMINAL_RUN_STATUSES


def test_error_message_names_both_states() -> None:
    with pytest.raises(InvalidTransitionError, match="from completed to running"):
        check_run_transition(RunStatus.COMPLETED, RunStatus.RUNNING)
