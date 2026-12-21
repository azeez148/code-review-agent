"""Show a review run on GitHub as a check run.

Responsibility:
    Open the run's check when work starts and complete it when the review ends, but
    only while the result still describes the pull request. Close the checks of runs
    that ended without a result.

Owns:
    The check's name, its conclusion, the texts of unfinished checks, and the decision
    not to publish.

Does not own:
    HTTP and retries (``github.client``), or stages, leases and run state
    (``runs.pipeline``), the text of a result (``runs.report``), or when a check needs
    closing (``runs.service``).

Boundaries:
    Every public method may run again after a crash and then reaches the same end
    state. No transaction is open during a GitHub call.
"""

from dataclasses import dataclass
from http import HTTPStatus
from typing import Any, Final

from sqlalchemy import update
from sqlalchemy.orm import Session, sessionmaker

from review_agent.db.engine import transaction
from review_agent.github.client import CheckConclusion, CheckOutput, GitHubApiError, GitHubAppClient
from review_agent.runs.models import ReviewRun
from review_agent.runs.pipeline import StopRunError
from review_agent.runs.service import request_check_close
from review_agent.runs.states import ACTIVE_RUN_STATUSES, RunStatus
from review_agent.runs.target import RunTarget, RunTargets

CHECK_NAME: Final = "ai-review"

IN_PROGRESS: Final = CheckOutput("Review in progress", "The review of this commit has started.")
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
class WantedRun:
    """A run whose result is of use, and what GitHub just said about its repository.

    Our database also knows ``is_private``, but only from the last webhook.
    """

    target: RunTarget
    is_private: bool


def _external_id(run_id: int) -> str:
    return f"run-{run_id}"


class CheckPublisher:
    """Publishes runs of allowlisted repositories; safe to share between threads."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        github: GitHubAppClient,
        targets: RunTargets,
    ) -> None:
        """``targets`` decides which repositories may be written to."""
        self._session_factory = session_factory
        self._github = github
        self._targets = targets

    def open_check(self, run_id: int) -> dict[str, Any]:
        """Stage: show the run as "in progress" on its commit.

        Raises:
            StopRunError: if the repository is no longer on the allowlist.
        """
        return {"check_run_id": self._ensure_check(self._targets.load_allowed(run_id))}

    def confirm_wanted(self, run_id: int) -> WantedRun:
        """Return the run if its result would still be of use.

        Asks GitHub as well as our database: the webhook about a new push may be late or
        lost.

        Raises:
            StopRunError: if the run ended, the PR moved on, or the repository is no longer
                on the allowlist. Ending the run then also asks for its check to be closed.
            OutdatedReadError: if GitHub's answer is older than what we know; retry.
        """
        target = self._targets.load_allowed(run_id)
        if target.status not in ACTIVE_RUN_STATUSES:
            # The pipeline will notice that too, and leave the run as it is.
            raise StopRunError(RunStatus.CANCELLED, "run_already_ended")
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
        return WantedRun(target, is_private=pr.is_private)

    def publish_result(self, run_id: int, output: CheckOutput) -> dict[str, Any]:
        """Stage: complete the check, if the result is still wanted.

        Raises:
            StopRunError, OutdatedReadError: see ``confirm_wanted``.
        """
        target = self.confirm_wanted(run_id).target
        check_run_id = self._ensure_check(target)
        self._github.complete_check_run(
            target.installation_id,
            target.repository,
            check_run_id,
            # Never "success", also without findings: no policy decided that (D23).
            conclusion="neutral",
            output=output,
        )
        return {"check_run_id": check_run_id, "conclusion": "neutral"}

    def close_check(self, run_id: int) -> bool:
        """Close the check of a run that ended without a result; return whether we did.

        Does nothing if there is no check, or if we may not or cannot write to the
        repository any more.
        """
        target = self._targets.load(run_id)
        closing = _CLOSINGS.get(target.status)
        if closing is None or not target.accessible or not self._targets.is_allowed(target):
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

    def _ensure_check(self, target: RunTarget) -> int:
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
