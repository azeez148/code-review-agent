"""Show a review run on GitHub as a check run.

Responsibility:
    Open the run's check when work starts and complete it when the review ends, but
    only while the result still describes the pull request. Close the checks of runs
    that ended without a result.

Owns:
    The check's name, texts and conclusion, and the decision not to publish.

Does not own:
    HTTP and retries (``github.client``), or stages, leases and run state
    (``runs.pipeline``), or when a check needs closing (``runs.service``).

Boundaries:
    Every public method may run again after a crash and then reaches the same end
    state. No transaction is open during a GitHub call.
"""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from typing import Any, Final

from sqlalchemy import and_, select, update
from sqlalchemy.orm import Session, sessionmaker

from review_agent.db.engine import transaction
from review_agent.github.client import CheckConclusion, CheckOutput, GitHubApiError, GitHubAppClient
from review_agent.github.models import Installation, PullRequest, Repository
from review_agent.runs.models import ReviewRun
from review_agent.runs.pipeline import StopRunError
from review_agent.runs.service import request_check_close
from review_agent.runs.states import ACTIVE_RUN_STATUSES, RunStatus

CHECK_NAME: Final = "ai-review"

IN_PROGRESS: Final = CheckOutput("Review in progress", "The review of this commit has started.")
# Honest about what happened: nothing was reviewed, so the result is never "success" (D23).
PLACEHOLDER_RESULT: Final = CheckOutput(
    "No code was reviewed yet",
    "The review pipeline ran from start to finish, but its review steps are still "
    "placeholders. This result says nothing about the quality of the code.",
)
STOPPED: Final = CheckOutput(
    "Review stopped", "The pull request changed or was closed before this review finished."
)
FAILED: Final = CheckOutput(
    "Review could not finish",
    "Something went wrong on our side, so this commit was not reviewed. Push a new commit "
    "to start another review.",
)
# How to close the check of a run that ended without a result. A failure on our side
# says nothing about the code, so it is neutral.
_CLOSINGS: Final[dict[str, tuple[CheckConclusion, CheckOutput]]] = {
    RunStatus.SUPERSEDED: ("cancelled", STOPPED),
    RunStatus.CANCELLED: ("cancelled", STOPPED),
    RunStatus.FAILED: ("neutral", FAILED),
}


class OutdatedReadError(Exception):
    """GitHub described the PR as it was before an event we already know about."""


@dataclass(frozen=True, slots=True)
class _Target:
    run_id: int
    status: str
    head_sha: str
    check_run_id: int | None
    pr_number: int
    pr_updated_at: datetime
    repository: str
    installation_id: int
    accessible: bool


def _external_id(run_id: int) -> str:
    return f"run-{run_id}"


class CheckPublisher:
    """Publishes runs of allowlisted repositories; safe to share between threads."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        github: GitHubAppClient,
        review_repositories: Collection[str],
    ) -> None:
        """``review_repositories`` is the allowlist, in lower case."""
        self._session_factory = session_factory
        self._github = github
        self._review_repositories = review_repositories

    def open_check(self, run_id: int) -> dict[str, Any]:
        """Stage: show the run as "in progress" on its commit.

        Raises:
            StopRunError: if the repository is no longer on the allowlist.
        """
        return {"check_run_id": self._ensure_check(self._load_allowed(run_id))}

    def publish_result(self, run_id: int) -> dict[str, Any]:
        """Stage: complete the check, if the PR still has this commit and is open.

        GitHub is asked, not our database: the webhook about a new push may be late or
        lost.

        Raises:
            StopRunError: if the PR moved on or the repository is no longer on the
                allowlist. Ending the run then also asks for its check to be closed.
            OutdatedReadError: if GitHub's answer is older than what we know; retry.
        """
        target = self._load_allowed(run_id)
        pr = self._github.get_pull_request_state(
            target.installation_id, target.repository, target.pr_number
        )
        # Reads can lag behind webhooks. Believing an old head would end the right run.
        if pr.updated_at < target.pr_updated_at:
            raise OutdatedReadError
        if not pr.is_open:
            raise StopRunError(RunStatus.CANCELLED, "pull_request_closed")
        if pr.head_sha != target.head_sha:
            raise StopRunError(RunStatus.SUPERSEDED, "new_head_commit")

        check_run_id = self._ensure_check(target)
        self._github.complete_check_run(
            target.installation_id,
            target.repository,
            check_run_id,
            conclusion="neutral",
            output=PLACEHOLDER_RESULT,
        )
        return {"check_run_id": check_run_id, "conclusion": "neutral"}

    def close_check(self, run_id: int) -> bool:
        """Close the check of a run that ended without a result; return whether we did.

        Does nothing if there is no check, or if we may not or cannot write to the
        repository any more.
        """
        target = self._load(run_id)
        closing = _CLOSINGS.get(target.status)
        if closing is None or not target.accessible or not self._is_allowed(target):
            return False
        conclusion, output = closing
        try:
            # A worker can die after creating the check but before saving its ID.
            check_run_id = target.check_run_id or self._github.find_check_run(
                target.installation_id,
                target.repository,
                name=CHECK_NAME,
                head_sha=target.head_sha,
                external_id=_external_id(run_id),
            )
            if check_run_id is None:
                return False
            self._github.complete_check_run(
                target.installation_id,
                target.repository,
                check_run_id,
                conclusion=conclusion,
                output=output,
            )
        except GitHubApiError as exc:
            if exc.status_code == HTTPStatus.NOT_FOUND:  # gone, or no longer visible to us
                return False
            raise
        return True

    def _is_allowed(self, target: _Target) -> bool:
        """Checked here as well as at run creation: the list may have changed since."""
        return target.repository.lower() in self._review_repositories

    def _load_allowed(self, run_id: int) -> _Target:
        target = self._load(run_id)
        if not self._is_allowed(target):
            raise StopRunError(RunStatus.CANCELLED, "repository_not_enabled")
        return target

    def _load(self, run_id: int) -> _Target:
        with transaction(self._session_factory) as session:
            row = session.execute(
                select(
                    ReviewRun.id,
                    ReviewRun.status,
                    ReviewRun.head_sha,
                    ReviewRun.github_check_run_id,
                    PullRequest.number,
                    PullRequest.github_updated_at,
                    Repository.full_name,
                    Installation.github_installation_id,
                    and_(
                        Installation.deleted_at.is_(None),
                        Installation.suspended_at.is_(None),
                        Repository.removed_at.is_(None),
                    ),
                )
                .join(PullRequest, ReviewRun.pull_request_id == PullRequest.id)
                .join(Repository, PullRequest.repository_id == Repository.id)
                .join(Installation, Repository.installation_id == Installation.id)
                .where(ReviewRun.id == run_id)
            ).one()
        return _Target(*row)

    def _ensure_check(self, target: _Target) -> int:
        """Return the run's check ID, creating the check if this run has none."""
        if target.check_run_id is not None:
            return target.check_run_id
        check_run_id = self._github.ensure_check_run(
            target.installation_id,
            target.repository,
            name=CHECK_NAME,
            head_sha=target.head_sha,
            external_id=_external_id(target.run_id),
            output=IN_PROGRESS,
        )
        # Deliberately not fenced: the check exists on GitHub even if this worker just
        # lost the run, and whoever closes it needs to know its ID.
        with transaction(self._session_factory) as session:
            status = session.scalar(
                update(ReviewRun)
                .where(ReviewRun.id == target.run_id)
                .values(github_check_run_id=check_run_id)
                .returning(ReviewRun.status)
            )
            # If the run ended while we were creating the check, the first request to
            # close it may have found nothing. The row lock means one side always sees
            # the other.
            if status not in ACTIVE_RUN_STATUSES:
                request_check_close(session, target.run_id)
        return check_run_id
