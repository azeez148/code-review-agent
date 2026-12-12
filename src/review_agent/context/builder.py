"""Choose and lay out the code a reviewer sees, within a token budget.

Responsibility:
    For each file to review: check its content against its patch, replace secrets, and
    pick a view (a few lines around each change, more lines, or the whole file).

Owns:
    The views, the order in which the budget is spent, the token estimate and the
    reasons a file is dropped.

Does not own:
    Selecting files (``scope``), reading them (``github``), or prompt wording (Phase 5).

Boundaries:
    Everything left out is listed. Output depends only on the input: files are handled
    in path order and nothing depends on timing or set order.
"""

import math
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from review_agent.context.secrets import redact_lines
from review_agent.scope.files import ReviewFile
from review_agent.scope.patch import LineKind

DEFAULT_MAX_TOKENS: Final = 60_000  # per run (D25)
WHOLE_FILE_LINES: Final = 400  # longer files are shown in excerpts
CLOSE_LINES: Final = 3  # around each change, in the smallest view
AROUND_LINES: Final = 20  # around each change, in the wider view
_BYTES_PER_TOKEN: Final = 3  # code averages nearer 4; a low guess must not overflow
_FILE_OVERHEAD_TOKENS: Final = 20  # the path and the markup around each file


class DropReason(StrEnum):
    """Why a file chosen for review is not shown."""

    TOO_LARGE = "too_large"  # above the read limit
    MISSING = "missing"  # GitHub has no such content, for example for a submodule
    NOT_TEXT = "not_text"  # not UTF-8, or contains NUL bytes
    MISMATCH = "mismatch"  # the content disagrees with the patch
    OVER_BUDGET = "over_budget"


@dataclass(frozen=True, slots=True)
class SourceFile:
    """A file to review and its content at the head commit, or why there is none."""

    file: ReviewFile
    content: bytes | DropReason


@dataclass(frozen=True, slots=True)
class CodeLine:
    """A shown line: ``number`` is its place in the new file; removed lines have none."""

    number: int | None
    kind: LineKind
    text: str


@dataclass(frozen=True, slots=True)
class FileContext:
    """The code shown for one file, as runs of consecutive lines."""

    path: str
    language: str
    whole: bool
    excerpts: tuple[tuple[CodeLine, ...], ...]
    redacted_lines: int

    def render(self) -> str:
        """Number the lines, mark changes with + and -, and show gaps as ``...``."""
        return "\n     ...\n".join(
            "\n".join(_render_line(line) for line in excerpt) for excerpt in self.excerpts
        )

    @property
    def tokens(self) -> int:
        """The estimated cost of showing this file."""
        return estimate_tokens(self.render()) + estimate_tokens(self.path) + _FILE_OVERHEAD_TOKENS


@dataclass(frozen=True, slots=True)
class DroppedFile:
    """A file chosen for review that is not shown."""

    path: str
    reason: DropReason


@dataclass(frozen=True, slots=True)
class ReviewContext:
    """Everything a reviewer is shown, and what was left out."""

    files: tuple[FileContext, ...]
    dropped: tuple[DroppedFile, ...]

    @property
    def tokens(self) -> int:
        """The estimated cost of all shown files."""
        return sum(file.tokens for file in self.files)

    @property
    def is_partial(self) -> bool:
        """Whether a file chosen for review is missing."""
        return bool(self.dropped)


def estimate_tokens(text: str) -> int:
    """A cautious token count, until Phase 5 can ask the provider."""
    return math.ceil(len(text.encode()) / _BYTES_PER_TOKEN)


def build_context(
    sources: Iterable[SourceFile], *, max_tokens: int = DEFAULT_MAX_TOKENS
) -> ReviewContext:
    """Show as many files as fit, then show them more fully while the budget allows.

    Coverage comes first: each file gets its smallest view, in path order, before any
    file gets a wider one. Wider views are then granted one level at a time to all
    files, so one large file can't use the budget alone.
    """
    dropped: list[DroppedFile] = []
    views: list[list[FileContext]] = []
    for source in sorted(sources, key=lambda source: source.file.path):
        result = _views(source)
        if isinstance(result, DropReason):
            dropped.append(DroppedFile(source.file.path, result))
        else:
            views.append(result)

    level: dict[int, int] = {}
    used = 0
    for index, options in enumerate(views):
        if used + options[0].tokens <= max_tokens:
            level[index] = 0
            used += options[0].tokens
        else:
            dropped.append(DroppedFile(options[0].path, DropReason.OVER_BUDGET))
    for wider in (1, 2):
        for index in sorted(level):
            options = views[index]
            if wider < len(options) and level[index] == wider - 1:
                extra = options[wider].tokens - options[wider - 1].tokens
                if used + extra <= max_tokens:
                    level[index] = wider
                    used += extra
    return ReviewContext(
        tuple(views[index][level[index]] for index in sorted(level)),
        tuple(sorted(dropped, key=lambda file: file.path)),
    )


def _views(source: SourceFile) -> list[FileContext] | DropReason:
    """The ways to show a file, smallest first, or why it can't be shown."""
    file = source.file
    if isinstance(source.content, DropReason):
        return source.content
    if b"\0" in source.content:
        return DropReason.NOT_TEXT
    try:
        text = source.content.decode("utf-8")
    except UnicodeDecodeError:
        return DropReason.NOT_TEXT
    # Split as the patch parser does, so both agree on every line.
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    if any(
        line.number is not None
        and (line.number > len(lines) or lines[line.number - 1] != line.text)
        for hunk in file.hunks
        for line in hunk.lines
    ):
        return DropReason.MISMATCH
    if lines:
        lines[0] = lines[0].removeprefix("\ufeff")
    shown, redacted = redact_lines(lines)

    # Removed lines, keyed by the number of the new line they came before.
    removed: defaultdict[int, list[str]] = defaultdict(list)
    changes: list[tuple[int, int]] = []
    for hunk in file.hunks:
        positions: list[int] = []
        next_number = (
            max((line.number for line in hunk.lines if line.number is not None), default=hunk.start)
            + 1
        )
        gone: list[tuple[int, str]] = []
        for line in reversed(hunk.lines):
            if line.number is not None:
                next_number = line.number
                if line.kind is LineKind.ADDED:
                    positions.append(line.number)
            else:
                gone.append((next_number, line.text))
                positions.append(next_number)
        gone.reverse()
        hidden, count = redact_lines([text for _, text in gone])
        redacted += count
        for (before, _), text in zip(gone, hidden, strict=True):
            removed[min(before, len(lines) + 1)].append(text)
        if positions:
            changes.append((min(positions), max(positions)))

    def view(ranges: list[tuple[int, int]], *, whole: bool = False) -> FileContext:
        excerpts = []
        for start, end in ranges:
            excerpt: list[CodeLine] = []
            last = len(lines) + 1 if end == len(lines) else end
            for number in range(start, last + 1):
                excerpt.extend(CodeLine(None, LineKind.REMOVED, text) for text in removed[number])
                if number <= end:
                    kind = LineKind.ADDED if number in file.added_lines else LineKind.CONTEXT
                    excerpt.append(CodeLine(number, kind, shown[number - 1]))
            excerpts.append(tuple(excerpt))
        return FileContext(file.path, file.language, whole, tuple(excerpts), redacted)

    options = [view(_around(changes, margin, len(lines))) for margin in (CLOSE_LINES, AROUND_LINES)]
    if len(lines) <= WHOLE_FILE_LINES:
        options.append(view([(1, len(lines))], whole=True))
    unique = [options[0]]
    for option in options[1:]:
        if option.excerpts != unique[-1].excerpts:
            unique.append(option)
        elif option.whole:
            unique[-1] = option  # the same lines, but known to be the whole file
    return unique


def _around(changes: Sequence[tuple[int, int]], margin: int, size: int) -> list[tuple[int, int]]:
    """Widen each changed range by ``margin`` lines and merge those that touch."""
    merged: list[tuple[int, int]] = []
    for low, high in sorted(changes):
        start, end = max(1, low - margin), min(size, high + margin)
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _render_line(line: CodeLine) -> str:
    number = "" if line.number is None else str(line.number)
    return f"{number:>6} {line.kind.value}| {line.text.removesuffix(chr(13))}"
