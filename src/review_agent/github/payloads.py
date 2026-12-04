"""Typed models for the parts of GitHub webhook payloads we use.

Responsibility:
    Validate untrusted payload JSON into small, immutable models before any of it
    reaches the database.

Owns:
    The payload shapes for ``installation``, ``installation_repositories`` and
    ``pull_request`` events, and derived facts such as ``is_fork``.

Does not own:
    What to do with an event (``webhooks.handlers``) or how rows change
    (``github.store``).

Boundaries:
    Lives in ``github`` because these are GitHub's object shapes; ``webhooks`` depends
    on ``github``, never the reverse. Only fields we use are declared; unknown fields
    are ignored because GitHub adds fields over time. Validation errors are reported
    by field path, never with input values, since payloads can contain code and user
    content.
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# Git object IDs: 40 hex characters (SHA-1) or 64 (SHA-256 repositories).
_SHA_PATTERN = r"^[0-9a-f]{40}([0-9a-f]{24})?$"


class _Payload(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class Account(_Payload):
    """A GitHub user, organisation or bot."""

    id: int
    login: str = Field(min_length=1, max_length=255)
    type: str = Field(min_length=1, max_length=32)


class InstallationInfo(_Payload):
    """The full installation object sent with installation events."""

    id: int
    account: Account
    suspended_at: datetime | None = None


class InstallationRef(_Payload):
    """The installation as referenced by other events: its ID only."""

    id: int


class RepositoryInfo(_Payload):
    """A repository. Installation events omit ``default_branch``; PR events include it."""

    id: int
    full_name: str = Field(min_length=3, max_length=255)
    private: bool
    default_branch: str | None = Field(default=None, max_length=255)


class RepositoryRef(_Payload):
    """A repository referenced from a branch; only its ID matters to us."""

    id: int


class BranchRef(_Payload):
    """One side of a pull request: branch name, commit, and owning repository.

    ``repo`` is ``None`` when the head repository was deleted (for example a removed
    fork), which GitHub reports as ``null``.
    """

    ref: str = Field(min_length=1, max_length=255)
    sha: str = Field(pattern=_SHA_PATTERN)
    repo: RepositoryRef | None


class PullRequestInfo(_Payload):
    """The pull request snapshot carried by every ``pull_request`` event."""

    id: int
    number: int = Field(gt=0)
    state: Literal["open", "closed"]
    draft: bool = False
    merged: bool | None = None
    updated_at: datetime
    user: Account
    base: BranchRef
    head: BranchRef

    @property
    def is_fork(self) -> bool:
        """Whether the PR's code comes from another repository (untrusted, threat T9).

        A deleted head repository counts as a fork: we can no longer show it isn't.
        """
        return (
            self.head.repo is None
            or self.base.repo is None
            or (self.head.repo.id != self.base.repo.id)
        )


class InstallationEvent(_Payload):
    """``installation``: created, deleted, suspend, unsuspend, new_permissions_accepted."""

    action: str
    installation: InstallationInfo
    repositories: list[RepositoryInfo] = []


class InstallationRepositoriesEvent(_Payload):
    """``installation_repositories``: repositories added to or removed from the App."""

    action: str
    installation: InstallationInfo
    repositories_added: list[RepositoryInfo] = []
    repositories_removed: list[RepositoryInfo] = []


class PullRequestEvent(_Payload):
    """``pull_request``: any action; all carry the full PR snapshot."""

    action: str
    installation: InstallationRef
    repository: RepositoryInfo
    pull_request: PullRequestInfo
