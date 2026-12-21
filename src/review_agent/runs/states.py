"""State machines for review runs and their stages, as pure functions.

Responsibility:
    Define the legal states and transitions, and reject anything else.

Owns:
    ``RunStatus``, ``RunOutcome``, ``StageStatus``, the transition tables, and
    ``InvalidTransitionError``.

Does not own:
    Persisting states (``runs.models`` and services) or deciding *when* to move.

Boundaries:
    No I/O and no database: callers check a transition here before writing it, so the
    rules can be tested exhaustively in isolation. Constraints in migration 0003
    enforce the most important rules again at the database level.
"""

from enum import StrEnum
from typing import Final


class RunStatus(StrEnum):
    """Where a run is in its lifecycle."""

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SUPERSEDED = "superseded"


class RunOutcome(StrEnum):
    """What a completed run came to (only completed runs have an outcome).

    ``REVIEWED`` is not a verdict: an AI answered, and its findings say the rest. It must
    never be read as "passed", because code under review can talk a model into silence.
    The three verdicts are for the policy stage (Phase 11).
    """

    NOT_REVIEWED = "not_reviewed"  # the check says why
    REVIEWED = "reviewed"
    PASSED = "passed"
    CHANGES_REQUESTED = "changes_requested"
    BLOCKED = "blocked"


class StageStatus(StrEnum):
    """Where one stage of a run is."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"


ACTIVE_RUN_STATUSES: Final = frozenset({RunStatus.QUEUED, RunStatus.RUNNING})
TERMINAL_RUN_STATUSES: Final = frozenset(
    {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.SUPERSEDED}
)

# A run whose worker crashed stays RUNNING: its lease expires and another worker
# resumes it, so there is deliberately no RUNNING -> QUEUED transition. Terminal
# states have no exits, so a late or revived worker can never resurrect a finished run.
_RUN_TRANSITIONS: Final[dict[RunStatus, frozenset[RunStatus]]] = {
    RunStatus.QUEUED: frozenset({RunStatus.RUNNING, RunStatus.CANCELLED, RunStatus.SUPERSEDED}),
    RunStatus.RUNNING: frozenset(
        {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.SUPERSEDED}
    ),
    RunStatus.COMPLETED: frozenset(),
    RunStatus.FAILED: frozenset(),
    RunStatus.CANCELLED: frozenset(),
    RunStatus.SUPERSEDED: frozenset(),
}

# A stage left RUNNING by a crashed worker is re-run on resume (RUNNING -> RUNNING with
# a higher attempt count); a FAILED stage may be retried. Succeeded and skipped stages
# are checkpoints: a resumed run never repeats them.
_STAGE_TRANSITIONS: Final[dict[StageStatus, frozenset[StageStatus]]] = {
    StageStatus.PENDING: frozenset({StageStatus.RUNNING, StageStatus.SKIPPED}),
    StageStatus.RUNNING: frozenset(
        {StageStatus.RUNNING, StageStatus.SUCCEEDED, StageStatus.FAILED}
    ),
    StageStatus.FAILED: frozenset({StageStatus.RUNNING}),
    StageStatus.SUCCEEDED: frozenset(),
    StageStatus.SKIPPED: frozenset(),
}


class InvalidTransitionError(ValueError):
    """A requested state change is not allowed by the state machine."""


def can_transition_run(current: RunStatus, target: RunStatus) -> bool:
    """Whether a run may move from ``current`` to ``target``."""
    return target in _RUN_TRANSITIONS[current]


def check_run_transition(current: RunStatus, target: RunStatus) -> None:
    """Raise ``InvalidTransitionError`` unless the run transition is legal."""
    if not can_transition_run(current, target):
        msg = f"review run cannot move from {current.value} to {target.value}"
        raise InvalidTransitionError(msg)


def can_transition_stage(current: StageStatus, target: StageStatus) -> bool:
    """Whether a stage may move from ``current`` to ``target``."""
    return target in _STAGE_TRANSITIONS[current]


def check_stage_transition(current: StageStatus, target: StageStatus) -> None:
    """Raise ``InvalidTransitionError`` unless the stage transition is legal."""
    if not can_transition_stage(current, target):
        msg = f"review stage cannot move from {current.value} to {target.value}"
        raise InvalidTransitionError(msg)
