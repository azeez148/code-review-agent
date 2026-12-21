"""Execute one review run: claim it, run its stages with checkpoints, finish it.

Responsibility:
    Run a review run's stages in order so that it survives crashes, duplicates and
    being superseded, and so that no worker writes to a run it no longer owns.

Owns:
    Leases and heartbeats, fenced writes, stage checkpoints, the attempt limit, and
    the stage list (``evaluate_policy`` is a placeholder until Phase 11).

Does not own:
    Message delivery and retry timing (``runs.worker``), GitHub checks
    (``runs.publisher``) or ending runs because of an event (``runs.service``).

Boundaries:
    Every write starts with ``_fence``: still running, and the lease is ours. Stages
    run outside any transaction, because an AI call can take minutes. What a stage wants
    to store is written together with its checkpoint, so either both exist or neither.
"""

import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Any, Final

from dramatiq.middleware import Interrupt
from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from review_agent.audit.events import record_audit
from review_agent.db.engine import transaction
from review_agent.log import get_logger
from review_agent.runs.models import ReviewRun, ReviewStage
from review_agent.runs.service import installation_id_of, request_check_close
from review_agent.runs.states import (
    RunOutcome,
    RunStatus,
    StageStatus,
    check_run_transition,
    check_stage_transition,
)

LEASE_S: Final = 90.0  # renewed every third of this
MAX_ATTEMPTS: Final = 3  # counted when claiming, so worker crashes count too

STAGE_NAMES: Final = (
    "open_check",
    "resolve_config",
    "compute_scope",
    "build_context",
    "primary_review",
    "finalize_findings",
    "evaluate_policy",
    "publish",
)
# Its summary says what the run came to: "outcome" and "partial".
_OUTCOME_STAGE: Final = "finalize_findings"

type Summary = dict[str, Any]
type Execute = Callable[[int], Summary | StageResult]

_log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class StageResult:
    """A summary, and rows to store with it.

    ``save`` runs in the transaction that marks the stage as done, after checking that the
    run is still ours. So expensive results are never stored twice, and never by a worker
    that lost the run.
    """

    summary: Summary
    save: Callable[[Session], None]


@dataclass(frozen=True, slots=True)
class Stage:
    """A named step; ``execute`` receives the run ID and returns a small JSON summary.

    The summary is stored, so it must never contain code or text from a pull request.
    """

    name: str
    execute: Execute


def _placeholder(_run_id: int) -> dict[str, Any]:
    return {"placeholder": True}


def create_stages(real: Mapping[str, Execute] | None = None) -> tuple[Stage, ...]:
    """Return the stages in order, with placeholders for those not in ``real``.

    Without arguments, nothing is read from or written to GitHub.
    """
    real = real or {}
    if unknown := real.keys() - set(STAGE_NAMES):
        msg = f"unknown stages: {sorted(unknown)}"
        raise ValueError(msg)
    return tuple(Stage(name, real.get(name, _placeholder)) for name in STAGE_NAMES)


STAGES: Final = create_stages()


class ExecutionResult(StrEnum):
    """How an execution ended; all of these mean the message is finished with."""

    COMPLETED = "completed"
    STOPPED = "stopped"  # a stage found that the run is no longer wanted
    FAILED = "failed"  # the attempt limit was already used up, e.g. by crashes
    NOT_CLAIMED = "not_claimed"  # a duplicate: finished, or owned by another worker
    LEASE_LOST = "lease_lost"  # superseded, cancelled, or taken over meanwhile


class LeaseLostError(Exception):
    """This worker no longer owns the run and must not write to it."""


class StopRunError(Exception):
    """Raised by a stage to end the run now: it is no longer wanted, and nothing failed.

    ``reason`` is stored in the audit trail, so it must be a short fixed code.
    """

    def __init__(self, status: RunStatus, reason: str) -> None:
        """End the run as ``status``: superseded or cancelled."""
        self.status = status
        self.reason = reason
        super().__init__(reason)


class StageFailedError(Exception):
    """A stage failed. Names the stage and error type only.

    Dramatiq copies tracebacks into RabbitMQ messages and logs, and a stage's original
    error could contain code, so it is never chained to this one.
    """


def execute_run(
    session_factory: sessionmaker[Session],
    run_id: int,
    owner: str,
    *,
    stages: Sequence[Stage] = STAGES,
    lease_s: float = LEASE_S,
) -> ExecutionResult:
    """Claim and execute a run, resuming after its last finished stage.

    Args:
        session_factory: Creates the short transactions around each step.
        run_id: The run to execute.
        owner: Must be unique per execution, not per process: it is the fencing token.
        stages: The stages, in order.
        lease_s: Lease length in seconds.

    Raises:
        StageFailedError: if a stage failed; the caller should retry the message.
    """
    attempt = _claim(session_factory, run_id, owner, lease_s)
    if attempt is None:
        return ExecutionResult.NOT_CLAIMED
    try:
        if attempt > MAX_ATTEMPTS:
            with transaction(session_factory) as session:
                _finish(session, run_id, owner, RunStatus.FAILED, {"reason": "attempts_exhausted"})
            return ExecutionResult.FAILED
        with _heartbeat(session_factory, run_id, owner, lease_s):
            if not _run_stages(session_factory, run_id, owner, attempt, stages):
                return ExecutionResult.STOPPED
            with transaction(session_factory) as session:
                _finish(session, run_id, owner, RunStatus.COMPLETED, {})
    except LeaseLostError:
        return ExecutionResult.LEASE_LOST
    return ExecutionResult.COMPLETED


def _lease_until(lease_s: float) -> Any:
    return func.now() + timedelta(seconds=lease_s)


def _claim(
    session_factory: sessionmaker[Session], run_id: int, owner: str, lease_s: float
) -> int | None:
    """Take the run if it is queued or its lease is free or expired; return the attempt."""
    with transaction(session_factory) as session:
        return session.scalar(
            update(ReviewRun)
            .where(
                ReviewRun.id == run_id,
                or_(
                    ReviewRun.status == RunStatus.QUEUED,
                    (ReviewRun.status == RunStatus.RUNNING)
                    & or_(
                        ReviewRun.lease_expires_at.is_(None),
                        ReviewRun.lease_expires_at < func.now(),
                    ),
                ),
            )
            .values(
                status=RunStatus.RUNNING,
                lease_owner=owner,
                lease_expires_at=_lease_until(lease_s),
                attempt=ReviewRun.attempt + 1,
                started_at=func.coalesce(ReviewRun.started_at, func.now()),
                updated_at=func.now(),
            )
            .returning(ReviewRun.attempt)
        )


def _fence(session: Session, run_id: int, owner: str, **values: Any) -> None:
    """Update the run only if we still own it; locks it until the transaction ends."""
    owned = session.scalar(
        update(ReviewRun)
        .where(
            ReviewRun.id == run_id,
            ReviewRun.lease_owner == owner,
            ReviewRun.status == RunStatus.RUNNING,
        )
        .values(updated_at=func.now(), **values)
        .returning(ReviewRun.id)
        .execution_options(synchronize_session=False)
    )
    if owned is None:
        raise LeaseLostError


@contextmanager
def _heartbeat(
    session_factory: sessionmaker[Session], run_id: int, owner: str, lease_s: float
) -> Iterator[None]:
    """Renew the lease in the background while the block runs."""
    stop = threading.Event()

    def renew() -> None:
        while not stop.wait(lease_s / 3):
            try:
                with transaction(session_factory) as session:
                    _fence(session, run_id, owner, lease_expires_at=_lease_until(lease_s))
            except LeaseLostError:
                return
            except SQLAlchemyError as exc:  # try again; fencing keeps us safe meanwhile
                _log.warning("heartbeat_failed", run_id=run_id, error_type=type(exc).__name__)

    thread = threading.Thread(target=renew, name=f"heartbeat-{run_id}", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def _run_stages(
    session_factory: sessionmaker[Session],
    run_id: int,
    owner: str,
    attempt: int,
    stages: Sequence[Stage],
) -> bool:
    """Run the unfinished stages; return ``False`` if one of them stopped the run."""
    with transaction(session_factory) as session:
        _fence(session, run_id, owner)
        session.execute(
            insert(ReviewStage)
            .values(
                [{"run_id": run_id, "name": s.name, "position": i} for i, s in enumerate(stages)]
            )
            .on_conflict_do_nothing(index_elements=[ReviewStage.run_id, ReviewStage.name])
        )
        done = set(
            session.scalars(
                select(ReviewStage.name).where(
                    ReviewStage.run_id == run_id,
                    ReviewStage.status.in_([StageStatus.SUCCEEDED, StageStatus.SKIPPED]),
                )
            )
        )

    for stage in stages:
        if stage.name in done:
            continue
        with transaction(session_factory) as session:
            _fence(session, run_id, owner, current_stage=stage.name)
            row = _move_stage(session, run_id, stage.name, StageStatus.RUNNING)
            row.attempt += 1
            row.started_at = func.now()
            row.finished_at = None
            row.error_type = None

        error_type: str | None = None
        stop: StopRunError | None = None
        result: Summary | StageResult = {}
        try:
            result = stage.execute(run_id)
        except StopRunError as exc:
            stop = exc
            result = {"stopped": exc.reason}
        except (Exception, Interrupt) as exc:  # Interrupt: Dramatiq's time limit
            error_type = type(exc).__name__

        if error_type is None:
            try:
                with transaction(session_factory) as session:
                    _fence(session, run_id, owner)
                    row = _move_stage(session, run_id, stage.name, StageStatus.SUCCEEDED)
                    row.finished_at = func.now()
                    if isinstance(result, StageResult):
                        row.summary = result.summary
                        result.save(session)
                    else:
                        row.summary = result
                    if stop is not None:
                        _finish(session, run_id, owner, stop.status, {"reason": stop.reason})
                        return False
            except SQLAlchemyError as exc:  # its message can quote the rows
                error_type = type(exc).__name__

        if error_type is not None:
            _record_stage_failure(session_factory, run_id, owner, attempt, stage.name, error_type)
            msg = f"stage {stage.name} failed: {error_type}"
            raise StageFailedError(msg)  # outside the except block, so nothing is chained
    return True


def _move_stage(session: Session, run_id: int, name: str, target: StageStatus) -> ReviewStage:
    row = session.scalars(
        select(ReviewStage).where(ReviewStage.run_id == run_id, ReviewStage.name == name)
    ).one()
    check_stage_transition(StageStatus(row.status), target)
    row.status = target.value
    return row


def _record_stage_failure(
    session_factory: sessionmaker[Session],
    run_id: int,
    owner: str,
    attempt: int,
    stage: str,
    error_type: str,
) -> None:
    """Mark the stage failed, then fail the run or free its lease for the next attempt."""
    _log.warning("stage_failed", stage=stage, error_type=error_type, attempt=attempt)
    with transaction(session_factory) as session:
        _fence(session, run_id, owner)
        row = _move_stage(session, run_id, stage, StageStatus.FAILED)
        row.finished_at = func.now()
        row.error_type = error_type
        if attempt >= MAX_ATTEMPTS:
            details = {"reason": "stage_failed", "stage": stage, "error_type": error_type}
            _finish(session, run_id, owner, RunStatus.FAILED, details)
        else:
            _fence(session, run_id, owner, lease_owner=None, lease_expires_at=None)


def _outcome(session: Session, run_id: int) -> tuple[RunOutcome, bool]:
    """Read from the checkpoint what the run came to, and whether code was left out.

    Without an answer from that stage, such as in a stack without GitHub, nothing was
    reviewed.
    """
    summary = session.scalar(
        select(ReviewStage.summary).where(
            ReviewStage.run_id == run_id, ReviewStage.name == _OUTCOME_STAGE
        )
    )
    summary = summary or {}
    outcome = RunOutcome(summary.get("outcome", RunOutcome.NOT_REVIEWED))
    return outcome, bool(summary.get("partial", False))


def _finish(
    session: Session, run_id: int, owner: str, target: RunStatus, details: dict[str, Any]
) -> None:
    """End the run and audit it, in the caller's transaction.

    Only a completed run has published its result; any other ending leaves a check
    to close.
    """
    check_run_transition(RunStatus.RUNNING, target)
    completed = target is RunStatus.COMPLETED
    outcome, partial = _outcome(session, run_id) if completed else (None, False)
    _fence(
        session,
        run_id,
        owner,
        status=target,
        outcome=outcome,
        partial=partial,
        finished_at=func.now(),
        lease_owner=None,
        lease_expires_at=None,
    )
    if not completed:
        request_check_close(session, run_id)
    record_audit(
        session,
        action=f"review_run_{target.value}",
        resource_type="review_run",
        resource_id=run_id,
        outcome="failure" if target is RunStatus.FAILED else "success",
        github_installation_id=installation_id_of(session, run_id),
        details=details,
    )
