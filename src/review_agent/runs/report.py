"""Describe a prepared review in the words shown on GitHub.

Responsibility:
    Turn the decisions about a run, and what an AI found, into the title and Markdown of
    its check.

Owns:
    The wording, and making text from a pull request safe to display.

Does not own:
    The decisions (``runs.preparation``), the findings (``runs.review``) or sending the
    text (``runs.publisher``).

Boundaries:
    Pure functions. File names, settings problems and everything a model wrote are untrusted
    (threat T7): they appear only inside ``code_span`` or ``prose``. Where secrets are is
    never shown. "Not reviewed" never looks like "nothing found".
"""

import re
import string
from collections.abc import Sequence
from typing import Final

from review_agent.config.repository import CONFIG_PATH
from review_agent.context.builder import DropReason
from review_agent.github.client import CheckOutput
from review_agent.review.validation import Finding
from review_agent.runs.preparation import MAX_FILES, PreparedReview
from review_agent.runs.review import ReviewResult, ReviewStatus
from review_agent.scope.files import SkipReason

MAX_BYTES: Final = 64_000  # GitHub allows 65,535 characters; bytes are never fewer
MAX_LISTED: Final = 50  # per list
_MAX_SHOWN: Final = 120  # characters of a name

# For the title and the first paragraph when there is no review.
_NOT_REVIEWED: Final[dict[ReviewStatus, tuple[str, str]]] = {
    ReviewStatus.SWITCHED_OFF: ("reviews are switched off", "No files would be reviewed."),
    ReviewStatus.NO_CODE: ("no code to review", "This change has no code that can be reviewed."),
    ReviewStatus.NOT_CONFIGURED: (
        "AI review is not set up",
        "AI review is not set up on this installation. This check shows what a review would cover.",
    ),
    ReviewStatus.PRIVATE_CODE: (
        "this repository is private",
        # Not "nothing was sent": it can have been public at an earlier attempt.
        "The AI that is set up on this installation may only receive code from public "
        "repositories.",
    ),
    ReviewStatus.RUN_LIMIT: (
        "spending limit per review",
        "The review was not started: it could cost more than the limit for one review. Earlier "
        "attempts for this commit count too, also if they were interrupted.",
    ),
    ReviewStatus.MONTH_LIMIT: (
        "monthly spending limit",
        "The review was not started: the spending limit for this month is reached.",
    ),
    ReviewStatus.REFUSED: (
        "the AI declined",
        "The AI provider declined to review this change. That can happen with "
        "security-related code, and does not mean that something is wrong with it.",
    ),
    ReviewStatus.CUT_OFF: (
        "the review became too long",
        "The AI did not finish within the allowed length, so its answer was not used. "
        "A smaller pull request may help.",
    ),
    ReviewStatus.UNUSABLE: (
        "unusable answer",
        "The AI's answer did not have the expected form, so it was not used.",
    ),
    ReviewStatus.UNAVAILABLE: (
        "the AI is not available",
        "The AI provider was not available, also after several attempts. Push a new commit "
        "to start another review.",
    ),
    ReviewStatus.NO_ANSWER: (
        "no answer from the AI",
        "The connection to the AI provider broke before an answer arrived. Push a new commit "
        "to start another review.",
    ),
    ReviewStatus.REJECTED: (
        "the AI provider did not accept the request",
        "Common causes are a wrong API key and a used-up quota or balance. The owner of this "
        "installation can find the reason in its logs.",
    ),
}
_SAYS_NOTHING: Final = "**This code was not reviewed.** The check says nothing about its quality."
# What GitHub turns into a mention, a reference or a link even if the Markdown is escaped,
# because it looks at the finished text. An invisible space in between prevents it. Formulas
# need the other way, which GitHub documents. Checked with its own renderer on 2026-12-12.
_ACTIVE: Final = re.compile(r"[@#:](?=\S)|www(?=\.)", re.IGNORECASE)
_PUNCTUATION: Final = re.compile(f"([{re.escape(string.punctuation)}])")
_INVISIBLE_SPACE: Final = "\N{ZERO WIDTH SPACE}"
_PLAIN_DOLLAR: Final = "<span>$</span>"
_REASONS: Final[dict[SkipReason | DropReason, str]] = {
    SkipReason.DELETED: "deleted",
    SkipReason.IGNORED: "ignored by the repository's settings",
    SkipReason.UNSUPPORTED: "not a supported language",
    SkipReason.VENDORED: "third-party code",
    SkipReason.GENERATED: "generated code",
    SkipReason.NO_CHANGES: "no lines to review",
    SkipReason.NO_PATCH: "**not covered**: GitHub shows no changes for it, often because of size",
    SkipReason.UNREADABLE: "**not covered**: its changes could not be read",
    SkipReason.TOO_MANY_FILES: f"**not covered**: more than {MAX_FILES} files to review",
    DropReason.TOO_LARGE: "**not covered**: the file is too large",
    DropReason.NOT_TEXT: "**not covered**: not UTF-8 text",
    DropReason.MISMATCH: "**not covered**: its content does not match its changes",
    DropReason.MISSING: "**not covered**: GitHub has no content for it",
    DropReason.OVER_BUDGET: "**not covered**: the review's size limit was reached",
}


def code_span(text: str) -> str:
    """Show untrusted text literally: no links, images, mentions or hidden characters.

    Markdown ends a code span at a run of backticks as long as the opening one, so the
    fence is made longer than any run in the text.
    """
    if len(text) > _MAX_SHOWN:
        half = _MAX_SHOWN // 2
        text = f"{text[:half]}…{text[-half:]}"
    text = _printable(text)
    longest = max((len(run) for run in re.findall("`+", text)), default=0)
    fence = "`" * (longest + 1)
    padding = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{padding}{text}{padding}{fence}"


def prose(text: str) -> str:
    """Show untrusted sentences as one plain paragraph; only `code` keeps its meaning.

    Everything else is escaped: formatting, links, images, HTML, mentions and formulas.
    """
    pieces = re.split(r"`([^`\n]+)`", text)
    return "".join(
        code_span(piece) if index % 2 else _plain(piece) for index, piece in enumerate(pieces)
    )


def _plain(text: str) -> str:
    text = _printable(re.sub(r"\s+", " ", text))
    text = _ACTIVE.sub(lambda match: match[0] + _INVISIBLE_SPACE, text)
    return _PUNCTUATION.sub(r"\\\1", text).replace(r"\$", _PLAIN_DOLLAR)


def _printable(text: str) -> str:
    return "".join(char if char.isprintable() else "\N{REPLACEMENT CHARACTER}" for char in text)


def describe(review: PreparedReview, result: ReviewResult) -> CheckOutput:
    """Write the text of a finished run's check."""
    reviewed = result.status is ReviewStatus.REVIEWED
    settings = _settings(review)
    if review.scope is None or review.context is None:
        title, explanation = _NOT_REVIEWED[ReviewStatus.SWITCHED_OFF]
        return CheckOutput(f"Not reviewed: {title}", f"{explanation}\n\n{settings}")

    shown = {file.path: file for file in review.context.files}
    covered = [
        f"{code_span(file.path)}: {_count(len(file.added_lines), 'changed line')}, "
        f"{'whole file' if shown[file.path].whole else 'the code around each change'}"
        for file in review.scope.files
        if file.path in shown
    ]
    left_out = sorted(
        [(file.path, _REASONS[file.reason]) for file in review.scope.skipped]
        + [(file.path, _REASONS[file.reason]) for file in review.context.dropped],
        # What should have been covered first: the list may be cut.
        key=lambda item: (not item[1].startswith("**"), item[0]),
    )

    is_partial = review.scope.is_partial or review.context.is_partial
    if reviewed:
        title = _count(len(result.findings), "finding") if result.findings else "No findings"
        title += f" in {_count(len(covered), 'file')}"
        parts = [
            f"An AI ({code_span(result.model or 'unknown')}) read the changed code. It can be "
            "wrong and it can miss problems, so this is not an approval."
        ]
    else:
        reason, explanation = _NOT_REVIEWED[result.status]
        title = f"Not reviewed: {reason}"
        parts = [_SAYS_NOTHING, explanation]
    if is_partial:
        title += " (incomplete)" if reviewed else ""
        parts.append("**Incomplete:** some code that should be reviewed is not covered.")
    if result.findings:
        parts.append(f"### Findings ({len(result.findings)})")
        parts += [_finding(number, finding) for number, finding in enumerate(result.findings, 1)]
    parts.append(settings)
    if review.scope.truncated:
        parts.append("The pull request is so large that GitHub did not list every file.")
    parts.append(_section("Reviewed" if reviewed else "Would be reviewed", covered))
    parts.append(
        _section("Left out", [f"{code_span(path)}: {reason}" for path, reason in left_out])
    )
    hidden = sum(file.redacted_lines for file in review.context.files)
    if hidden:
        parts.append(
            f"{_count(hidden, 'line')} that may contain a secret "
            f"{('was' if hidden == 1 else 'were') if reviewed else 'would be'} hidden from the AI."
        )
    return CheckOutput(title, _join(parts))


def _finding(number: int, finding: Finding) -> str:
    lines = (
        f"line {finding.start_line}"
        if finding.start_line == finding.end_line
        else f"lines {finding.start_line} to {finding.end_line}"
    )
    kind = finding.category.value.replace("_", " ")
    text = (
        f"**{number}. {finding.severity.value.capitalize()}: {prose(finding.title)}**\n"
        f"{code_span(finding.path)}, {lines} ({kind}, {finding.confidence.value} confidence)\n\n"
        f"{prose(finding.explanation)}"
    )
    if finding.recommendation:
        text += f"\n\nSuggestion: {prose(finding.recommendation)}"
    return text


def _join(parts: Sequence[str]) -> str:
    """Join the parts while they fit; the most important come first."""
    text = ""
    for part in parts:
        if len(text.encode()) + len(part.encode()) > MAX_BYTES:
            return f"{text}The rest is left out: the text is too long for GitHub."
        text += f"{part}\n\n"
    return text.rstrip()


def _settings(review: PreparedReview) -> str:
    commit = f"the base commit ({review.base_sha[:7]})"
    if review.settings.source == "file":
        text = f"**Settings:** `{CONFIG_PATH}` from {commit}."
    elif review.settings.source == "invalid":
        text = (
            f"**Settings:** `{CONFIG_PATH}` in {commit} is invalid, so the default settings "
            f"were used. Problem: {code_span(review.settings.problem or 'unknown')}"
        )
    else:
        text = f"**Settings:** the defaults; {commit} sets none in `{CONFIG_PATH}`."
    if review.changes_settings:
        text += (
            f"\n\nThis pull request changes `{CONFIG_PATH}`. That does not affect its own "
            "review; the change applies once it is merged."
        )
    return text


def _section(title: str, items: Sequence[str]) -> str:
    lines = [f"### {title} ({len(items)})", ""]
    lines += [f"- {item}" for item in items[:MAX_LISTED]] or ["None."]
    if len(items) > MAX_LISTED:
        lines.append(f"- and {len(items) - MAX_LISTED} more")
    return "\n".join(lines)


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")
