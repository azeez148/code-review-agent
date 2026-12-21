"""Decide which of a model's findings to believe.

Responsibility:
    Check every candidate against the code that was sent, and split the candidates into
    accepted and rejected ones.

Owns:
    The checks, the reasons for rejecting, the cleaning of the model's text, and how many
    findings a run may have.

Does not own:
    The form of the answer (``review.schema``), storing findings or displaying them
    (``runs``, Phase 5a Task 4).

Boundaries:
    Pure functions that never raise because of what a model wrote: one bad finding must not
    cost the others. The checks prove that a finding is about real, changed code. They can't
    prove that its claim is true, nor notice a problem the model left out.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from review_agent.context.builder import FileContext, ReviewContext
from review_agent.context.secrets import redact_lines
from review_agent.review.schema import (
    CandidateFinding,
    CandidateReview,
    Category,
    Confidence,
    Severity,
)
from review_agent.scope.files import ReviewFile

MAX_FINDINGS: Final = 10  # per run (D28)
MAX_TITLE: Final = 120  # characters
MAX_TEXT: Final = 1_200  # characters, for the explanation and the recommendation each
# Shorter quotes, such as "return" or ")", are in almost any code and prove nothing.
_MIN_QUOTE: Final = 8  # characters, without spaces
_LARGEST_LINE: Final = 2**31 - 1  # what a database integer can hold
# The prefix we put before each numbered line; models sometimes copy it.
_LINE_PREFIX: Final = re.compile(r"\s*\d+ [ +-]\| ?")

_SEVERITIES: Final = tuple(Severity)
_CONFIDENCES: Final = tuple(Confidence)


class RejectReason(StrEnum):
    """Why a finding is not shown."""

    UNKNOWN_FILE = "unknown_file"
    NO_TEXT = "no_text"  # the title or the explanation is empty
    OUTSIDE_CHANGE = "outside_change"  # points to a line that GitHub doesn't show (ADR-0012)
    QUOTE_TOO_SHORT = "quote_too_short"
    QUOTE_NOT_FOUND = "quote_not_found"  # nowhere in the file as it was sent
    QUOTE_ELSEWHERE = "quote_elsewhere"  # real code, but not at the lines pointed to
    LOW_CONFIDENCE = "low_confidence"
    DUPLICATE = "duplicate"
    OVER_LIMIT = "over_limit"  # fine, but the run has more serious ones


@dataclass(frozen=True, slots=True)
class Finding:
    """A finding with its text cleaned: secrets replaced and length limited.

    The text is still untrusted and must be made safe before it is displayed. The quote is
    left out on purpose: after the check we don't need it, and it is a customer's code.

    ``path`` is empty if the model named a file it wasn't sent; the lines of a rejected
    finding may be nonsense.
    """

    path: str
    start_line: int
    end_line: int
    category: Category
    severity: Severity
    confidence: Confidence
    title: str
    explanation: str
    recommendation: str


@dataclass(frozen=True, slots=True)
class RejectedFinding:
    """A finding that is not shown. Kept, because the reasons tell how to improve."""

    finding: Finding
    reason: RejectReason


@dataclass(frozen=True, slots=True)
class CheckedReview:
    """All findings of an answer. ``accepted`` holds the most serious ones first."""

    accepted: tuple[Finding, ...]
    rejected: tuple[RejectedFinding, ...]


def check_review(
    review: CandidateReview, files: Sequence[ReviewFile], context: ReviewContext
) -> CheckedReview:
    """Check each candidate by itself, then remove duplicates and keep the most serious.

    Args:
        review: The model's answer.
        files: The files in scope; they say which lines a finding may point to.
        context: What the model was shown, which must be the context the request was
            built from.
    """
    eligible = {file.path: file.eligible_lines for file in files}
    shown = [_ShownFile(file, eligible[file.path]) for file in context.files]

    believed: list[Finding] = []
    rejected: list[RejectedFinding] = []
    for candidate in review.findings:
        file = shown[candidate.file - 1] if 1 <= candidate.file <= len(shown) else None
        finding = _clean(candidate, file.path if file else "")
        reason = _objection(candidate, finding, file)
        if reason is None:
            believed.append(finding)
        else:
            rejected.append(RejectedFinding(finding, reason))

    accepted: list[Finding] = []
    for finding in sorted(believed, key=_rank):
        if any(_is_same_problem(finding, other) for other in accepted):
            rejected.append(RejectedFinding(finding, RejectReason.DUPLICATE))
        elif len(accepted) == MAX_FINDINGS:
            rejected.append(RejectedFinding(finding, RejectReason.OVER_LIMIT))
        else:
            accepted.append(finding)
    return CheckedReview(tuple(accepted), tuple(rejected))


class _ShownFile:
    """One file as the model saw it, ready for looking up quotes.

    All code is joined into one text without any white space, because models change
    indentation and line breaks when they copy. ``_spans`` says where each line is in it.
    """

    def __init__(self, file: FileContext, eligible: frozenset[int]) -> None:
        self.path = file.path
        self._eligible = eligible
        self._spans: dict[int, tuple[int, int]] = {}
        parts: list[str] = []
        position = 0
        for excerpt in file.excerpts:
            for line in excerpt:
                if line.number is None:  # a removed line: nothing can point to it
                    continue
                code = _squash(line.text)
                self._spans[line.number] = (position, position + len(code))
                parts.append(code)
                position += len(code)
            # A quote contains no white space by now, so it can't match across this gap.
            parts.append("\n")
            position += 1
        self._code = "".join(parts)

    def may_point_to(self, start: int, end: int) -> bool:
        """Whether all these lines are part of the change as GitHub shows it."""
        # range() makes no list, and all() stops at the first line outside the change, so
        # absurd numbers cost nothing.
        return start <= end and all(
            number in self._eligible and number in self._spans for number in range(start, end + 1)
        )

    def check_quote(self, quote: str, start: int, end: int) -> RejectReason | None:
        """Check that the quote is in the file and touches the given lines."""
        wanted = _squash("\n".join(_without_prefix(line) for line in quote.split("\n")))
        if len(wanted) < _MIN_QUOTE and not any(
            wanted and wanted == self._code[slice(*self._spans[number])]
            for number in range(start, end + 1)
        ):
            return RejectReason.QUOTE_TOO_SHORT
        first, last = self._spans[start][0], self._spans[end][1]
        # Any match inside this window overlaps the lines by at least one character.
        reach = len(wanted) - 1
        if wanted in self._code[max(0, first - reach) : last + reach]:
            return None
        if wanted in self._code:
            return RejectReason.QUOTE_ELSEWHERE
        return RejectReason.QUOTE_NOT_FOUND


def _objection(
    candidate: CandidateFinding, finding: Finding, file: _ShownFile | None
) -> RejectReason | None:
    """Return the first reason not to believe a candidate, if there is one."""
    if file is None:
        return RejectReason.UNKNOWN_FILE
    if not finding.title or not finding.explanation:
        return RejectReason.NO_TEXT
    if not file.may_point_to(candidate.start_line, candidate.end_line):
        return RejectReason.OUTSIDE_CHANGE
    # The file holds [REDACTED] where the model saw it, so an honest quote matches, and one
    # that fills in a guessed secret doesn't.
    objection = file.check_quote(candidate.quote, candidate.start_line, candidate.end_line)
    if objection is None and candidate.confidence is Confidence.LOW:
        return RejectReason.LOW_CONFIDENCE
    return objection


def _clean(candidate: CandidateFinding, path: str) -> Finding:
    return Finding(
        path=path,
        start_line=min(max(candidate.start_line, 0), _LARGEST_LINE),
        end_line=min(max(candidate.end_line, 0), _LARGEST_LINE),
        category=candidate.category,
        severity=candidate.severity,
        confidence=candidate.confidence,
        title=_clean_text(" ".join(candidate.title.split()), MAX_TITLE),
        explanation=_clean_text(candidate.explanation, MAX_TEXT),
        recommendation=_clean_text(candidate.recommendation, MAX_TEXT),
    )


def _clean_text(text: str, limit: int) -> str:
    # Secrets first: cutting could leave half a key, which no pattern recognises.
    lines, _ = redact_lines(text.split("\n"))
    clean = "\n".join(lines).strip()
    return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"


def _rank(finding: Finding) -> tuple[int, int, str, int]:
    """Sort key: most serious, then surest, then by place so that the order is stable."""
    return (
        _SEVERITIES.index(finding.severity),
        _CONFIDENCES.index(finding.confidence),
        finding.path,
        finding.start_line,
    )


def _is_same_problem(one: Finding, other: Finding) -> bool:
    """Whether two findings overlap in place, kind and at least half of their title's words.

    Place and kind alone are not enough: one line can have two different bugs, and losing a
    real one is worse than showing a problem twice.
    """
    if one.path != other.path or one.category is not other.category:
        return False
    if one.start_line > other.end_line or other.start_line > one.end_line:
        return False
    words, other_words = (set(re.findall(r"\w+", f.title.lower())) for f in (one, other))
    return 2 * len(words & other_words) >= len(words | other_words)


def _without_prefix(line: str) -> str:
    return line[match.end() :] if (match := _LINE_PREFIX.match(line)) else line


def _squash(text: str) -> str:
    return "".join(text.split())
