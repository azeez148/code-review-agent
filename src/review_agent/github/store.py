"""Write operations on the mirrored GitHub tables: idempotent upserts and soft deletes.

Responsibility:
    Apply validated snapshots of installations, repositories and pull requests to the
    database, so that replaying the same event, or receiving events out of order, can
    never move a row to an older state.

Owns:
    The SQL for ``installations``, ``repositories`` and ``pull_requests`` writes.

Does not own:
    Transactions (callers pass the session of their unit of work), payload validation
    (``webhooks.events``), or deciding which event triggers which write
    (``webhooks.handlers``).

Boundaries:
    These are raw ``INSERT ... ON CONFLICT`` statements, which bypass ORM ``onupdate``
    hooks, so every update sets ``updated_at`` explicitly.
"""

from collections.abc import Iterable, Mapping

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from review_agent.github.models import Installation, PullRequest, Repository
from review_agent.github.payloads import InstallationInfo, PullRequestInfo, RepositoryInfo


def upsert_installation(session: Session, info: InstallationInfo) -> int:
    """Insert or refresh an installation from its snapshot; return our row ID.

    ``deleted_at`` is never cleared here: installation IDs are not reused, so a late
    "created" event must not resurrect a deleted installation.
    """
    values = insert(Installation).values(
        github_installation_id=info.id,
        github_account_id=info.account.id,
        account_login=info.account.login,
        account_type=info.account.type,
        suspended_at=info.suspended_at,
    )
    upsert = values.on_conflict_do_update(
        index_elements=[Installation.github_installation_id],
        set_={
            "github_account_id": values.excluded.github_account_id,
            "account_login": values.excluded.account_login,
            "account_type": values.excluded.account_type,
            "suspended_at": values.excluded.suspended_at,
            "updated_at": func.now(),
        },
    ).returning(Installation.id)
    return session.execute(upsert).scalar_one()


def mark_installation_deleted(session: Session, github_installation_id: int) -> None:
    """Soft-delete an installation (keeps the first deletion time if repeated)."""
    session.execute(
        update(Installation)
        .where(
            Installation.github_installation_id == github_installation_id,
            Installation.deleted_at.is_(None),
        )
        .values(deleted_at=func.now(), updated_at=func.now())
    )


def find_installation(session: Session, github_installation_id: int) -> Installation | None:
    """Return the installation with this GitHub ID, deleted or not, if we know it."""
    return session.scalars(
        select(Installation).where(Installation.github_installation_id == github_installation_id)
    ).one_or_none()


def upsert_repositories(
    session: Session, installation_id: int, repositories: Iterable[RepositoryInfo]
) -> Mapping[int, int]:
    """Insert or refresh repositories under an installation; return GitHub ID -> our ID.

    Re-adding a previously removed repository clears ``removed_at``. A repository
    that moved to another installation (a transfer) is re-parented. Installation
    events omit ``default_branch``, so a missing value keeps the stored one.
    """
    ids: dict[int, int] = {}
    for repo in repositories:
        values = insert(Repository).values(
            installation_id=installation_id,
            github_repo_id=repo.id,
            full_name=repo.full_name,
            default_branch=repo.default_branch,
            is_private=repo.private,
            removed_at=None,
        )
        upsert = values.on_conflict_do_update(
            index_elements=[Repository.github_repo_id],
            set_={
                "installation_id": values.excluded.installation_id,
                "full_name": values.excluded.full_name,
                "default_branch": func.coalesce(
                    values.excluded.default_branch, Repository.default_branch
                ),
                "is_private": values.excluded.is_private,
                "removed_at": None,
                "updated_at": func.now(),
            },
        ).returning(Repository.id)
        ids[repo.id] = session.execute(upsert).scalar_one()
    return ids


def mark_repositories_removed(session: Session, github_repo_ids: Iterable[int]) -> None:
    """Soft-delete repositories the App lost access to (keeps the first removal time)."""
    repo_ids = list(github_repo_ids)
    if not repo_ids:
        return
    session.execute(
        update(Repository)
        .where(Repository.github_repo_id.in_(repo_ids), Repository.removed_at.is_(None))
        .values(removed_at=func.now(), updated_at=func.now())
    )


def upsert_pull_request(session: Session, repository_id: int, pr: PullRequestInfo) -> int | None:
    """Apply a PR snapshot unless we hold a newer one; return our row ID, or None if stale.

    The guard ``stored.github_updated_at <= incoming.github_updated_at`` runs inside the
    same atomic statement, so out-of-order or concurrent events cannot move the row
    back in time. Equal timestamps apply (several events can share a second). The
    statement also locks the PR row until commit, which run creation relies on.
    """
    values = insert(PullRequest).values(
        repository_id=repository_id,
        number=pr.number,
        github_pr_id=pr.id,
        author_login=pr.user.login,
        author_type=pr.user.type,
        state=pr.state,
        is_draft=pr.draft,
        is_fork=pr.is_fork,
        merged=bool(pr.merged),
        base_ref=pr.base.ref,
        base_sha=pr.base.sha,
        head_ref=pr.head.ref,
        head_sha=pr.head.sha,
        github_updated_at=pr.updated_at,
    )
    excluded = values.excluded
    upsert = values.on_conflict_do_update(
        index_elements=[PullRequest.repository_id, PullRequest.number],
        set_={
            "author_login": excluded.author_login,
            "author_type": excluded.author_type,
            "state": excluded.state,
            "is_draft": excluded.is_draft,
            "is_fork": excluded.is_fork,
            "merged": excluded.merged,
            "base_ref": excluded.base_ref,
            "base_sha": excluded.base_sha,
            "head_ref": excluded.head_ref,
            "head_sha": excluded.head_sha,
            "github_updated_at": excluded.github_updated_at,
            "updated_at": func.now(),
        },
        where=PullRequest.github_updated_at <= excluded.github_updated_at,
    ).returning(PullRequest.id)
    return session.execute(upsert).scalar_one_or_none()
