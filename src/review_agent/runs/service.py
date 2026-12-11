"""Decide which review runs should exist for a pull request, and make it so.

Responsibility:
    After a PR snapshot is applied, bring its runs in line with it: start, keep,
    supersede or cancel a run, according to the run policy.

Owns:
    The run policy (``skip_reason``), run creation with its outbox message, ending
    runs early, asking for their checks to be closed, and the audit events for those
    decisions.

Does not own:
    Applying PR snapshots (``github.store``), publishing outbox rows
    (``runs.relay``), executing runs (``runs.pipeline``) or calling GitHub.

Boundaries:
    Everything happens in the caller's transaction, and the caller must hold the PR
    row's lock (the PR upsert takes it), so decisions about one PR are serialised.
    Runs are ended immediately, not asked to stop: a worker's fenced writes then match
    no row, which is how it learns to stop.
"""

from collections.abc import Collection
from typing import Any, Final

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from review_agent.audit.events import record_audit
from review_agent.audit.models import AuditEvent
from review_agent.github.models import Installation, PullRequest, Repository
from review_agent.runs.models import OutboxMessage, ReviewRun
from review_agent.runs.states import ACTIVE_RUN_STATUSES, RunStatus, check_run_transition

REVIEW_RUN_TOPIC: Final = "review_run"
CLOSE_CHECK_TOPIC: Final = "close_check"

# These runs gave their commit an answer. Failed runs count, so a repeated event cannot
# cause an endless automatic retry loop. Cancelled and superseded runs never finished.
_ANSWERED: Final = (RunStatus.COMPLETED, RunStatus.FAILED)


def installation_id_of(session: Session, run_id: int) -> int | None:
    """Return the GitHub installation (tenant) a run belongs to, for audit events."""
    return session.scalar(
        select(Installation.github_installation_id)
        .join(Repository)
        .join(PullRequest)
        .join(ReviewRun, ReviewRun.pull_request_id == PullRequest.id)
        .where(ReviewRun.id == run_id)
    )


def request_check_close(session: Session, run_id: int) -> None:
    """Ask a worker to close the check of a run that ended without a result.

    An outbox message in the caller's transaction: it is sent only if the run really
    ended, and nothing here waits for GitHub.
    """
    session.add(OutboxMessage(topic=CLOSE_CHECK_TOPIC, payload={"run_id": run_id}))


def cancel_inaccessible_runs(
    session: Session, github_installation_id: int, *, delivery_id: str | None = None
) -> None:
    """Cancel an installation's active runs in repositories we can no longer access.

    Access is lost when the App is uninstalled or suspended, or a repository is removed.
    Left alone, those runs would fail, and a failed run counts as an answer: the commit
    would not be reviewed if access came back.
    """
    context = {"github_installation_id": github_installation_id, "delivery_id": delivery_id}
    runs = session.scalars(
        select(ReviewRun)
        .join(PullRequest, ReviewRun.pull_request_id == PullRequest.id)
        .join(Repository, PullRequest.repository_id == Repository.id)
        .join(Installation, Repository.installation_id == Installation.id)
        .where(
            Installation.github_installation_id == github_installation_id,
            ReviewRun.status.in_(ACTIVE_RUN_STATUSES),
            or_(
                Installation.deleted_at.is_not(None),
                Installation.suspended_at.is_not(None),
                Repository.removed_at.is_not(None),
            ),
        )
        .order_by(ReviewRun.id)
        .with_for_update(of=ReviewRun)
    ).all()
    for run in runs:
        _end_run(session, run, RunStatus.CANCELLED, "access_lost", context)


def skip_reason(pr: PullRequest, review_repositories: Collection[str]) -> str | None:
    """Return why an open PR gets no automatic run, or ``None`` if it should (D20)."""
    if pr.repository.full_name.lower() not in review_repositories:
        return "repository_not_enabled"
    if pr.is_fork:
        return "fork"
    if pr.author_type == "Bot":
        return "bot_author"
    if pr.is_draft:
        return "draft"
    return None


def sync_runs(
    session: Session,
    pull_request_id: int,
    *,
    github_installation_id: int,
    review_repositories: Collection[str],
    delivery_id: str | None = None,
) -> ReviewRun | None:
    """Make the PR's runs match its current state; return a run only if one was created.

    ``review_repositories`` is the allowlist, in lower case; repositories outside it get
    no runs. Safe to call repeatedly: an unchanged PR changes nothing.
    """
    pr = session.get_one(PullRequest, pull_request_id, populate_existing=True)
    context = {"github_installation_id": github_installation_id, "delivery_id": delivery_id}

    # Locking the run as well makes a worker finishing it right now wait, or makes us
    # see its result, before we decide anything.
    active = session.scalars(
        select(ReviewRun)
        .where(ReviewRun.pull_request_id == pr.id, ReviewRun.status.in_(ACTIVE_RUN_STATUSES))
        .with_for_update()
    ).one_or_none()

    if pr.state == "closed":
        if active is not None:
            _end_run(session, active, RunStatus.CANCELLED, "pull_request_closed", context)
        return None

    reason = skip_reason(pr, review_repositories)
    if reason is not None:
        if active is not None:
            _end_run(session, active, RunStatus.CANCELLED, reason, context)
        _audit_skip_once(session, pr, reason, context)
        return None

    if active is not None and active.head_sha == pr.head_sha:
        return None

    answered_id = session.scalars(
        select(ReviewRun.id)
        .where(
            ReviewRun.pull_request_id == pr.id,
            ReviewRun.head_sha == pr.head_sha,
            ReviewRun.status.in_(_ANSWERED),
        )
        .order_by(ReviewRun.id.desc())
        .limit(1)
    ).one_or_none()

    # The old run must be inactive in the database before a new one may be inserted.
    if active is not None:
        _end_run(session, active, RunStatus.SUPERSEDED, "new_head_commit", context)
    if answered_id is not None:  # e.g. a force-push back to an already reviewed commit
        if active is not None:
            active.superseded_by_id = answered_id
        return None

    run = _create_run(session, pr, context)
    if active is not None:
        active.superseded_by_id = run.id
    return run


def _create_run(session: Session, pr: PullRequest, context: dict[str, Any]) -> ReviewRun:
    """Insert a queued run with its outbox message and audit event."""
    # Earlier runs for this commit were all cancelled or superseded; counting them
    # gives each attempt its own key. The PR lock keeps the count stable.
    earlier = session.scalar(
        select(func.count())
        .select_from(ReviewRun)
        .where(ReviewRun.pull_request_id == pr.id, ReviewRun.head_sha == pr.head_sha)
    )
    run = ReviewRun(
        pull_request_id=pr.id,
        head_sha=pr.head_sha,
        base_sha=pr.base_sha,
        trigger="pull_request",
        idempotency_key=f"{pr.id}:{pr.head_sha}:{(earlier or 0) + 1}",
    )
    session.add(run)
    session.flush()
    session.add(OutboxMessage(topic=REVIEW_RUN_TOPIC, payload={"run_id": run.id}))
    record_audit(
        session,
        action="review_run_created",
        resource_type="review_run",
        resource_id=run.id,
        details={"pull_request_id": pr.id, "head_sha": pr.head_sha},
        **context,
    )
    return run


def _end_run(
    session: Session, run: ReviewRun, target: RunStatus, reason: str, context: dict[str, Any]
) -> None:
    """End an active run early and release its lease."""
    check_run_transition(RunStatus(run.status), target)
    run.status = target.value
    run.finished_at = func.now()
    run.lease_owner = None
    run.lease_expires_at = None
    if run.started_at is not None:  # otherwise no worker can have opened a check
        request_check_close(session, run.id)
    session.flush()
    record_audit(
        session,
        action=f"review_run_{target.value}",
        resource_type="review_run",
        resource_id=run.id,
        details={"reason": reason, "head_sha": run.head_sha},
        **context,
    )


def _audit_skip_once(
    session: Session, pr: PullRequest, reason: str, context: dict[str, Any]
) -> None:
    """Record a skip once per commit and reason, not for every label or edit event."""
    details = {"reason": reason, "head_sha": pr.head_sha}
    already_recorded = session.scalars(
        select(AuditEvent.id)
        .where(
            AuditEvent.resource_type == "pull_request",
            AuditEvent.resource_id == str(pr.id),
            AuditEvent.action == "review_run_skipped",
            AuditEvent.details == details,
        )
        .limit(1)
    ).one_or_none()
    if already_recorded is None:
        record_audit(
            session,
            action="review_run_skipped",
            resource_type="pull_request",
            resource_id=pr.id,
            outcome="skipped",
            details=details,
            **context,
        )
