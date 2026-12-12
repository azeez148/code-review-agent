"""Select the files of a comparison to review.

Responsibility:
    Sort changed files into "review" and "skip, because".

Owns:
    The supported languages (D10), the generated and vendored patterns, and what makes
    a review partial.

Does not own:
    Patch parsing (``scope.patch``) or where ignore patterns come from (``config``).

Boundaries:
    Every changed file ends up in exactly one of the two lists: a skipped file is always
    reported, so nobody can quietly hide code from review by where they put it.
"""

from collections.abc import Collection
from dataclasses import dataclass
from enum import StrEnum
from fnmatch import fnmatchcase
from pathlib import PurePosixPath
from typing import Final

from review_agent.github.changes import ChangedFile, Comparison
from review_agent.scope.patch import Hunk, LineKind, MalformedPatchError, parse_patch

_LANGUAGES: Final = {
    ".py": "python",
    ".pyi": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
}

# Folders holding other people's code, or code written by a tool.
_VENDORED_FOLDERS: Final = frozenset(
    {"node_modules", "bower_components", "vendor", "third_party", "site-packages", ".venv", "venv"}
)
_GENERATED_FOLDERS: Final = frozenset({"dist", "build", "generated", "__generated__", ".next"})
_GENERATED_ENDINGS: Final = (
    ".min.js",
    ".bundle.js",
    ".generated.ts",
    ".generated.js",
    ".g.ts",
    "_pb2.py",
    "_pb2.pyi",
    "_pb2_grpc.py",
)


class SkipReason(StrEnum):
    """Why a changed file is not reviewed."""

    DELETED = "deleted"
    IGNORED = "ignored"  # by the repository's own settings
    UNSUPPORTED = "unsupported"  # not a language we review; includes lock files
    VENDORED = "vendored"
    GENERATED = "generated"
    NO_CHANGES = "no_changes"  # for example renamed only
    NO_PATCH = "no_patch"  # GitHub shows none, usually because the change is too large
    UNREADABLE = "unreadable"
    TOO_MANY_FILES = "too_many_files"


# We would have reviewed these but could not, which makes the review partial.
_MISSED: Final = frozenset({SkipReason.NO_PATCH, SkipReason.UNREADABLE, SkipReason.TOO_MANY_FILES})


@dataclass(frozen=True, slots=True)
class ReviewFile:
    """A file to review, with its changes."""

    path: str
    language: str
    blob_sha: str
    hunks: tuple[Hunk, ...]

    @property
    def eligible_lines(self) -> frozenset[int]:
        """Lines a finding may point to: those GitHub shows on the new side (ADR-0012)."""
        return frozenset(
            line.number for hunk in self.hunks for line in hunk.lines if line.number is not None
        )

    @property
    def added_lines(self) -> frozenset[int]:
        """The eligible lines that are new or changed."""
        return frozenset(
            line.number
            for hunk in self.hunks
            for line in hunk.lines
            if line.number is not None and line.kind is LineKind.ADDED
        )


@dataclass(frozen=True, slots=True)
class SkippedFile:
    """A changed file that is not reviewed."""

    path: str
    reason: SkipReason


@dataclass(frozen=True, slots=True)
class ReviewScope:
    """What a run reviews; ``truncated`` means GitHub did not list every file."""

    files: tuple[ReviewFile, ...]
    skipped: tuple[SkippedFile, ...]
    truncated: bool

    @property
    def is_partial(self) -> bool:
        """Whether code was left out that should have been reviewed."""
        return self.truncated or any(file.reason in _MISSED for file in self.skipped)


def select_files(
    comparison: Comparison, *, ignore: Collection[str] = (), max_files: int
) -> ReviewScope:
    """Decide what to review, in path order so the same input gives the same answer.

    Args:
        comparison: The changes to choose from.
        ignore: Patterns of paths to leave out; see ``is_ignored``.
        max_files: How many files to review at most.
    """
    files: list[ReviewFile] = []
    skipped: list[SkippedFile] = []
    for changed in sorted(comparison.files, key=lambda file: file.path):
        result = _examine(changed, ignore)
        if isinstance(result, ReviewFile) and len(files) >= max_files:
            result = SkipReason.TOO_MANY_FILES
        if isinstance(result, ReviewFile):
            files.append(result)
        else:
            skipped.append(SkippedFile(changed.path, result))
    return ReviewScope(tuple(files), tuple(skipped), comparison.truncated)


def is_ignored(path: str, patterns: Collection[str]) -> bool:
    """Whether a path matches any pattern, with rules close to ``.gitignore``.

    - ``*.gen.py``: no slash, so it matches the file name in any folder.
    - ``docs/``: everything inside the top-level folder ``docs``.
    - ``src/**/fixtures/*.py``: the whole path; ``**`` stands for any folders.
    """
    folders_and_name = path.split("/")
    for pattern in patterns:
        if "/" not in pattern:
            if fnmatchcase(folders_and_name[-1], pattern):
                return True
            continue
        full = pattern + "**" if pattern.endswith("/") else pattern
        if _matches(folders_and_name, full.removeprefix("/").split("/")):
            return True
    return False


def _matches(parts: list[str], pattern: list[str]) -> bool:
    """Match a path to a pattern, part by part, trying all readings of ``**`` at once.

    Not ``PurePath.full_match``: its regular expression backtracks, so a crafted pattern
    could keep a worker busy for hours. The work here is at most ``parts x pattern``.
    """

    def with_skips(positions: set[int]) -> set[int]:
        """Add the positions reached by letting ``**`` stand for nothing."""
        for start in sorted(positions):
            position = start
            while position < len(pattern) and pattern[position] == "**":
                position += 1
                positions.add(position)
        return positions

    positions = with_skips({0})  # how far into the pattern we may be
    for part in parts:
        following: set[int] = set()
        for position in positions:
            if position == len(pattern):
                continue
            if pattern[position] == "**":
                following.add(position)
            elif fnmatchcase(part, pattern[position]):
                following.add(position + 1)
        positions = with_skips(following)
    return len(pattern) in positions


def _examine(changed: ChangedFile, ignore: Collection[str]) -> ReviewFile | SkipReason:
    path = PurePosixPath(changed.path)
    language = _LANGUAGES.get(path.suffix.lower())
    folders = {part.lower() for part in path.parts[:-1]}
    reason: SkipReason | None = None
    if changed.status == "removed":
        reason = SkipReason.DELETED
    elif is_ignored(changed.path, ignore):
        reason = SkipReason.IGNORED
    elif language is None:
        reason = SkipReason.UNSUPPORTED
    elif folders & _VENDORED_FOLDERS:
        reason = SkipReason.VENDORED
    elif folders & _GENERATED_FOLDERS or path.name.lower().endswith(_GENERATED_ENDINGS):
        reason = SkipReason.GENERATED
    if reason is not None or language is None:
        return reason or SkipReason.UNSUPPORTED
    return _with_changes(changed, language)


def _with_changes(changed: ChangedFile, language: str) -> ReviewFile | SkipReason:
    if changed.patch is None:
        unchanged = changed.status in {"renamed", "copied", "unchanged"}
        return SkipReason.NO_CHANGES if unchanged else SkipReason.NO_PATCH
    if changed.blob_sha is None:
        return SkipReason.UNREADABLE
    try:
        hunks = parse_patch(changed.patch)
    except MalformedPatchError:
        return SkipReason.UNREADABLE
    file = ReviewFile(changed.path, language, changed.blob_sha, hunks)
    # A file emptied by the change has nothing left to point at.
    return file if file.eligible_lines else SkipReason.NO_CHANGES
