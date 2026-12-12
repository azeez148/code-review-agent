"""What a review run is about, and whether we may work on it.

Responsibility:
    Load the GitHub facts of a run in one short transaction, and enforce the allowlist.

Owns:
    ``RunTarget`` and the decision to stop runs of repositories that are not enabled.

Does not own:
    The allowlist's content (``settings``) or anything done with the target.

Boundaries:
    Reads the database only. Code and checks are touched only after ``load_allowed``.
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.orm import Session, sessionmaker

from review_agent.db.engine import transaction
from review_agent.github.models import Installation, PullRequest, Repository
from review_agent.runs.models import ReviewRun
from review_agent.runs.pipeline import StopRunError
from review_agent.runs.states import RunStatus


@dataclass(frozen=True, slots=True)
class RunTarget:
    """A run with the GitHub facts needed to act on it."""

    run_id: int
    status: str
    base_sha: str
    head_sha: str
    check_run_id: int | None
    pr_number: int
    pr_updated_at: datetime
    repository: str
    installation_id: int
    accessible: bool  # still installed, not suspended, repository not removed


class RunTargets:
    """Loads targets; safe to share between threads."""

    def __init__(
        self, session_factory: sessionmaker[Session], review_repositories: Collection[str]
    ) -> None:
        """``review_repositories`` is the allowlist, in lower case."""
        self._session_factory = session_factory
        self._review_repositories = review_repositories

    def is_allowed(self, target: RunTarget) -> bool:
        """Checked here as well as at run creation: the list may have changed since."""
        return target.repository.lower() in self._review_repositories

    def load_allowed(self, run_id: int) -> RunTarget:
        """Load a run's target.

        Raises:
            StopRunError: if the repository is no longer on the allowlist.
        """
        target = self.load(run_id)
        if not self.is_allowed(target):
            raise StopRunError(RunStatus.CANCELLED, "repository_not_enabled")
        return target

    def load(self, run_id: int) -> RunTarget:
        """Load a run's target, whatever its repository."""
        with transaction(self._session_factory) as session:
            # Typed by hand: SQLAlchemy's own types stop at ten columns.
            row: Sequence[Any] = session.execute(
                select(
                    ReviewRun.id,
                    ReviewRun.status,
                    ReviewRun.base_sha,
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
        return RunTarget(*row)
