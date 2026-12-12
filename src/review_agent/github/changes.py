"""What a pull request changes, as plain data.

Responsibility:
    Carry GitHub's answer to "what differs between these commits" to review logic.

Owns:
    ``ChangedFile`` and ``Comparison``.

Does not own:
    Fetching them (``github.client``) or interpreting them (``scope``).

Boundaries:
    Separate from the client so review logic can use these types without being able to
    call GitHub (ADR-0001).
"""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ChangedFile:
    """One file that differs between two commits.

    ``status`` is GitHub's word: added, modified, removed, renamed, copied, changed or
    unchanged. ``patch`` is ``None`` when GitHub shows none: binary files, very large
    changes, and renames without changes. ``blob_sha`` identifies the content after the
    change. Both paths and patches come from the pull request: untrusted.
    """

    path: str
    status: str
    blob_sha: str | None
    patch: str | None
    previous_path: str | None


@dataclass(frozen=True, slots=True)
class Comparison:
    """What a pull request changes; ``truncated`` means there may be more files."""

    files: tuple[ChangedFile, ...]
    truncated: bool
