"""ORM models for the GitHub entities we mirror: installations, repositories, pull requests.

Responsibility:
    Store the current known state of each tenant (installation), its repositories and
    their pull requests, as reported by GitHub webhooks.

Owns:
    The ``installations``, ``repositories`` and ``pull_requests`` tables and their
    constraints.

Does not own:
    How rows are updated from events (``webhooks.handlers``, Task 4) or review runs
    (Phase 3).

Boundaries:
    Ownership chain: pull_request -> repository -> installation. Every row reaches
    exactly one installation, which is the tenant (ADR-0019). Foreign keys are
    RESTRICT: uninstalls are soft deletes (``deleted_at``/``removed_at``); purging
    data is a deliberate job (Phase 10), never a cascade side effect.
"""

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from review_agent.db.base import Base, IdMixin, TimestampMixin

# Git object IDs: 40 hex chars for SHA-1, 64 for SHA-256 repositories.
SHA_LENGTH = 64


class Installation(IdMixin, TimestampMixin, Base):
    """One GitHub account (user or organisation) that installed the App: a tenant."""

    __tablename__ = "installations"

    github_installation_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    # Logins can be renamed; the account ID never changes.
    github_account_id: Mapped[int] = mapped_column(BigInteger)
    account_login: Mapped[str] = mapped_column(String(255))
    account_type: Mapped[str] = mapped_column(String(32))
    suspended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    repositories: Mapped[list["Repository"]] = relationship(back_populates="installation")


class Repository(IdMixin, TimestampMixin, Base):
    """A repository the installation granted the App access to."""

    __tablename__ = "repositories"

    installation_id: Mapped[int] = mapped_column(
        ForeignKey("installations.id", ondelete="RESTRICT"), index=True
    )
    github_repo_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    full_name: Mapped[str] = mapped_column(String(255))  # "owner/name"
    default_branch: Mapped[str | None] = mapped_column(String(255))
    is_private: Mapped[bool]
    # Set when access is removed (installation_repositories "removed"); cleared if re-added.
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    installation: Mapped[Installation] = relationship(back_populates="repositories")
    pull_requests: Mapped[list["PullRequest"]] = relationship(back_populates="repository")


class PullRequest(IdMixin, TimestampMixin, Base):
    """The latest known state of one pull request.

    ``github_updated_at`` is GitHub's own timestamp for the PR. Webhooks can arrive
    out of order; Task 4 applies an event only if it is not older than this value.
    """

    __tablename__ = "pull_requests"
    __table_args__ = (
        UniqueConstraint("repository_id", "number"),
        CheckConstraint("state IN ('open', 'closed')", name="state_valid"),
        CheckConstraint("number > 0", name="number_positive"),
    )

    repository_id: Mapped[int] = mapped_column(ForeignKey("repositories.id", ondelete="RESTRICT"))
    number: Mapped[int]
    github_pr_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    author_login: Mapped[str] = mapped_column(String(255))
    author_type: Mapped[str] = mapped_column(String(32))  # "User", "Bot", "Organization"
    state: Mapped[str] = mapped_column(String(16))
    is_draft: Mapped[bool]
    is_fork: Mapped[bool]  # head repository differs from base: untrusted code (threat T9)
    merged: Mapped[bool]
    base_ref: Mapped[str] = mapped_column(String(255))
    base_sha: Mapped[str] = mapped_column(String(SHA_LENGTH))
    head_ref: Mapped[str] = mapped_column(String(255))
    head_sha: Mapped[str] = mapped_column(String(SHA_LENGTH))
    github_updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    repository: Mapped[Repository] = relationship(back_populates="pull_requests")
