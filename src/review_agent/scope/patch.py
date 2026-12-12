"""Parse a file's patch into numbered lines.

Responsibility:
    Give every line of a unified diff its place in the new file.

Owns:
    The unified diff format.

Does not own:
    Which files are reviewed (``scope.files``).

Boundaries:
    The text is untrusted. Hunks are read by the line counts in their headers, so a
    line that merely looks like a header cannot mislead the parser, and a patch that
    contradicts its own counts is rejected rather than guessed at.
"""

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

_HUNK_HEADER: Final = re.compile(r"@@ -\d{1,9}(?:,(\d{1,9}))? \+(\d{1,9})(?:,(\d{1,9}))? @@")


class MalformedPatchError(ValueError):
    """The patch does not follow the unified diff format."""


class LineKind(StrEnum):
    """How a line relates to the change; the values are the diff's own markers."""

    CONTEXT = " "
    ADDED = "+"
    REMOVED = "-"


@dataclass(frozen=True, slots=True)
class PatchLine:
    """One line of a hunk; ``number`` is its place in the new file, if it is there."""

    kind: LineKind
    number: int | None
    text: str


@dataclass(frozen=True, slots=True)
class Hunk:
    """One block of nearby changes with the unchanged lines around them.

    ``start`` is the header's new-file line. When the hunk has no new-side lines (it only
    removes), Git sets it to the line the removal follows, or 0 at the top of the file.
    """

    lines: tuple[PatchLine, ...]
    start: int


def parse_patch(patch: str) -> tuple[Hunk, ...]:
    """Split a patch, as GitHub shows it, into hunks.

    Raises:
        MalformedPatchError: if it cannot be read with certainty.
    """
    # Not splitlines(): that also splits on characters Git does not treat as line ends
    # (form feeds, for example), which would shift every later line number.
    rows = patch.split("\n")
    hunks: list[Hunk] = []
    index = 0
    while index < len(rows):
        row = rows[index]
        if row == "" and index == len(rows) - 1:  # the patch ended with a newline
            break
        header = _HUNK_HEADER.match(row)
        if header is None:
            raise MalformedPatchError
        hunk, index = _read_hunk(rows, index + 1, header)
        hunks.append(hunk)
    if not hunks:
        raise MalformedPatchError
    return tuple(hunks)


def _read_hunk(rows: list[str], index: int, header: re.Match[str]) -> tuple[Hunk, int]:
    """Read the lines one header announces; return them and where they end."""
    old_count, new_start, new_count = header.groups()
    old_left = 1 if old_count is None else int(old_count)
    new_left = 1 if new_count is None else int(new_count)
    number = int(new_start)
    lines: list[PatchLine] = []
    while old_left or new_left:
        if index >= len(rows):
            raise MalformedPatchError
        marker, text = rows[index][:1], rows[index][1:]
        index += 1
        if marker == "\\":  # "\ No newline at end of file": about the line above
            continue
        try:
            # Some tools drop the single space of an empty unchanged line.
            kind = LineKind(marker or " ")
        except ValueError:
            raise MalformedPatchError from None
        old_left -= kind is not LineKind.ADDED
        new_left -= kind is not LineKind.REMOVED
        if old_left < 0 or new_left < 0:
            raise MalformedPatchError
        if kind is LineKind.REMOVED:
            lines.append(PatchLine(kind, None, text))
        else:
            lines.append(PatchLine(kind, number, text))
            number += 1
    while index < len(rows) and rows[index].startswith("\\"):
        index += 1
    return Hunk(tuple(lines), int(new_start)), index
