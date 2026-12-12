"""Describe a prepared review in the words shown on GitHub.

Responsibility:
    Turn the decisions about a run into the title and Markdown of its check.

Owns:
    The wording, and making text from a pull request safe to display.

Does not own:
    The decisions (``runs.preparation``) or sending the text (``runs.publisher``).

Boundaries:
    Pure functions. File names and settings problems are untrusted (threat T7): they
    appear only inside ``code_span``. Code is never shown, nor where secrets are.
"""

import re
from collections.abc import Sequence
from typing import Final

from review_agent.config.repository import CONFIG_PATH
from review_agent.context.builder import DropReason
from review_agent.github.client import CheckOutput
from review_agent.runs.preparation import MAX_FILES, PreparedReview
from review_agent.scope.files import SkipReason

# Together these keep the text below GitHub's limit of 65,535, even counted in bytes.
MAX_LISTED: Final = 50  # per list
_MAX_SHOWN: Final = 120  # characters of a name

_NOT_REVIEWED: Final = (
    "No AI has read this code yet: that part is still being built. This check shows what "
    "a review would cover. It says nothing about the quality of the code."
)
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
    text = "".join(char if char.isprintable() else "\N{REPLACEMENT CHARACTER}" for char in text)
    longest = max((len(run) for run in re.findall("`+", text)), default=0)
    fence = "`" * (longest + 1)
    padding = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{padding}{text}{padding}{fence}"


def describe(review: PreparedReview) -> CheckOutput:
    """Write the check's text for a run that was prepared but not reviewed."""
    settings = _settings(review)
    if review.scope is None or review.context is None:
        return CheckOutput("Reviews are switched off", f"{settings}\n\nNo files would be reviewed.")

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

    parts = [_NOT_REVIEWED, settings]
    if review.scope.is_partial or review.context.is_partial:
        parts.append("**Incomplete:** some code that should be reviewed is not covered.")
    if review.scope.truncated:
        parts.append("The pull request is so large that GitHub did not list every file.")
    parts.append(_section("Would be reviewed", covered))
    parts.append(
        _section("Left out", [f"{code_span(path)}: {reason}" for path, reason in left_out])
    )
    hidden = sum(file.redacted_lines for file in review.context.files)
    if hidden:
        parts.append(
            f"{_count(hidden, 'line')} that may contain a secret would be hidden from the AI."
        )
    title = f"No AI review yet: {_count(len(covered), 'file')} ready, {len(left_out)} left out"
    return CheckOutput(title, "\n\n".join(parts))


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
