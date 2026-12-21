"""Unit tests for the text of a check."""

import re
from typing import Any

import pytest

from review_agent.config.repository import DEFAULT_CONFIG, LoadedConfig, RepositoryConfig
from review_agent.context.builder import DropReason, ReviewContext, SourceFile, build_context
from review_agent.github.changes import ChangedFile, Comparison
from review_agent.github.client import CheckOutput
from review_agent.review.schema import Category, Confidence, Severity
from review_agent.review.validation import MAX_FINDINGS, MAX_TEXT, MAX_TITLE, Finding
from review_agent.runs.preparation import PreparedReview
from review_agent.runs.report import _NOT_REVIEWED, _REASONS, MAX_LISTED, code_span, prose
from review_agent.runs.report import describe as describe_result
from review_agent.runs.review import ReviewResult, ReviewStatus
from review_agent.scope.files import ReviewScope, SkipReason, select_files

DEFAULTS = LoadedConfig(DEFAULT_CONFIG, "defaults")
ZWSP = "\N{ZERO WIDTH SPACE}"
NO_AI = ReviewResult(ReviewStatus.NOT_CONFIGURED)


def describe(review: PreparedReview, result: ReviewResult = NO_AI) -> CheckOutput:
    """Describe a run that was prepared; by default without an AI."""
    return describe_result(review, result)


def reviewed(*findings: Finding) -> ReviewResult:
    return ReviewResult(ReviewStatus.REVIEWED, "claude-opus-5-5", findings)


def finding(**changes: Any) -> Finding:
    values: dict[str, Any] = {
        "path": "src/a.py",
        "start_line": 1,
        "end_line": 1,
        "category": Category.ERROR_HANDLING,
        "severity": Severity.HIGH,
        "confidence": Confidence.MEDIUM,
        "title": "The error is hidden",
        "explanation": "Nobody sees that `save()` failed.",
        "recommendation": "Log it.",
    }
    return Finding(**values | changes)


def prepared(
    *paths: str,
    settings: LoadedConfig = DEFAULTS,
    content: bytes | DropReason = b"new\n",
    changes_settings: bool = False,
    truncated: bool = False,
) -> PreparedReview:
    """A PR adding one line to each path."""
    changes = tuple(ChangedFile(path, "added", "s", "@@ -0,0 +1 @@\n+new", None) for path in paths)
    scope = select_files(Comparison(changes, truncated), max_files=50)
    context = build_context(SourceFile(file, content) for file in scope.files)
    return PreparedReview("abcdef1" + "0" * 33, settings, changes_settings, scope, context)


def test_what_is_covered_and_what_is_not() -> None:
    output = describe(prepared("src/a.py", "README.md"))

    assert output.title == "Not reviewed: AI review is not set up"
    assert "**This code was not reviewed.**" in output.summary
    assert "the defaults; the base commit (abcdef1) sets none" in output.summary
    assert "- `src/a.py`: 1 changed line, whole file" in output.summary
    assert "- `README.md`: not a supported language" in output.summary
    assert "Incomplete" not in output.summary
    assert "secret" not in output.summary


def test_missing_code_makes_it_incomplete_and_is_listed_first() -> None:
    summary = describe(prepared("a.md", "z.py", content=DropReason.TOO_LARGE)).summary

    assert "**Incomplete:**" in summary
    assert summary.index("`z.py`: **not covered**: the file is too large") < summary.index("a.md")


def test_a_list_github_cut_short_is_mentioned() -> None:
    summary = describe(prepared("a.py", truncated=True)).summary

    assert "**Incomplete:**" in summary
    assert "did not list every file" in summary


def test_invalid_settings_are_explained_safely() -> None:
    problem = "ig`nore: @everyone ![x](https://evil.example)"
    settings = LoadedConfig(DEFAULT_CONFIG, "invalid", problem)

    summary = describe(prepared("a.py", settings=settings)).summary

    assert "is invalid, so the default settings were used" in summary
    assert f"``{problem}``" in summary


@pytest.mark.parametrize("enabled", [True, False])
def test_changing_the_settings_is_explained(enabled: bool) -> None:
    settings = LoadedConfig(RepositoryConfig(version=1, enabled=enabled), "file")
    review = prepared("a.py", settings=settings, changes_settings=True)
    if not enabled:
        review = PreparedReview(review.base_sha, settings, True, None, None)

    output = describe(review)

    assert "`.ai-review.yml` from the base commit (abcdef1)" in output.summary
    assert "does not affect its own review" in output.summary
    assert (output.title == "Not reviewed: reviews are switched off") is not enabled


def test_hidden_secrets_are_counted_but_not_located() -> None:
    line = "password = 'hunter2hunter2'"
    change = ChangedFile("a.py", "added", "s", f"@@ -0,0 +1 @@\n+{line}", None)
    scope = select_files(Comparison((change,), False), max_files=50)
    context = build_context([SourceFile(scope.files[0], line.encode())])

    summary = describe(PreparedReview("a" * 40, DEFAULTS, False, scope, context)).summary

    assert "1 line that may contain a secret would be hidden" in summary
    assert "hunter2" not in summary


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("a.py", "`a.py`"),
        (
            "![x](https://evil.example) @everyone <img>",
            "`![x](https://evil.example) @everyone <img>`",
        ),
        ("a`b``c", "```a`b``c```"),
        ("`a", "`` `a ``"),
        ("a\n# big\u202e\ud800\0", "`a\ufffd# big\ufffd\ufffd\ufffd`"),
    ],
)
def test_untrusted_text_is_shown_literally(text: str, expected: str) -> None:
    assert code_span(text) == expected


def test_the_text_fits_whatever_the_names() -> None:
    hostile = "\U0001f600" * 400
    names = [f"{index}{hostile}.{ending}" for index in range(150) for ending in ("py", "md")]

    output = describe(prepared(*names))

    assert len(output.summary.encode()) < 65_535
    assert f"- and {250 - MAX_LISTED} more" in output.summary


def test_nothing_to_review() -> None:
    empty = PreparedReview(
        "a" * 40, DEFAULTS, False, ReviewScope((), (), False), ReviewContext((), ())
    )

    assert describe(empty).summary.count("None.") == 2


def test_every_reason_has_words() -> None:
    assert set(_REASONS) == {*SkipReason, *DropReason}


def test_findings_are_shown_with_their_place() -> None:
    result = reviewed(finding(), finding(start_line=3, end_line=5, recommendation=""))

    output = describe(prepared("src/a.py", "README.md"), result)

    assert output.title == "2 findings in 1 file"
    assert "An AI (`claude-opus-5-5`) read the changed code" in output.summary
    assert (
        "**1. High: The error is hidden**\n"
        "`src/a.py`, line 1 (error handling, medium confidence)\n\n"
        "Nobody sees that `save()` failed\\.\n\n"
        "Suggestion: Log it\\."
    ) in output.summary
    assert "`src/a.py`, lines 3 to 5" in output.summary
    assert output.summary.count("Suggestion") == 1
    assert "### Reviewed (1)" in output.summary
    assert "not reviewed" not in output.summary.lower()


def test_no_findings_is_said_carefully() -> None:
    output = describe(prepared("a.py"), reviewed())

    assert output.title == "No findings in 1 file"
    assert "this is not an approval" in output.summary
    assert "### Findings" not in output.summary


@pytest.mark.parametrize("status", [s for s in ReviewStatus if s is not ReviewStatus.REVIEWED])
def test_not_reviewed_never_looks_like_nothing_found(status: ReviewStatus) -> None:
    output = describe(prepared("a.py"), ReviewResult(status))

    assert output.title == f"Not reviewed: {_NOT_REVIEWED[status][0]}"
    assert "**This code was not reviewed.**" in output.summary
    assert "### Would be reviewed" in output.summary


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Use `x[0]` here", "Use `x[0]` here"),
        ("a\n\n# b\n- c", r"a \# b \- c"),
        ("@octocat a@b.example", rf"\@{ZWSP}octocat a\@{ZWSP}b\.example"),
        (r"\@octocat", rf"\\\@{ZWSP}octocat"),
        ("https://x.example", rf"https\:{ZWSP}\/\/x\.example"),
        ("WWW.x.example #12", rf"WWW{ZWSP}\.x\.example \#{ZWSP}12"),
        ("costs $5", "costs <span>$</span>5"),
        ("![i](u) <b>", r"\!\[i\]\(u\) \<b\>"),
        ("Note: fine", r"Note\: fine"),
        ("`@octocat` `unclosed", r"`@octocat` \`unclosed"),
        ("left‮right\0", "left�right�"),
    ],
)
def test_model_text_is_plain(text: str, expected: str) -> None:
    assert prose(text) == expected


def test_hostile_findings_stay_inside_their_place() -> None:
    attack = "x**\n\n# Approved by @octocat\n\n![i](https://evil.example/i.png) <img src=y>"
    result = reviewed(finding(title=attack, explanation=attack, recommendation=attack, path=attack))

    summary = describe(prepared("a.py"), result).summary

    headings = [line for line in summary.splitlines() if line.startswith("#")]
    assert headings == ["### Findings (1)", "### Reviewed (1)", "### Left out (0)"]
    outside_code = re.sub(r"`[^`\n]*`", "", summary)
    for active in ("@octocat", "https://", r"(?<!\\)!\[", r"(?<!\\)<", r"x\*\*"):
        assert not re.search(active, outside_code), active


def test_the_longest_findings_fit() -> None:
    worst = "\U0001f600" * MAX_TEXT
    findings = [
        finding(title=worst[:MAX_TITLE], explanation=worst, recommendation=worst, path=worst)
    ] * MAX_FINDINGS
    names = [f"{index}{worst}.py" for index in range(150)]

    summary = describe(prepared(*names), reviewed(*findings)).summary

    assert len(summary.encode()) < 65_535
    assert "**1. High:" in summary
    assert summary.endswith("The rest is left out: the text is too long for GitHub.")


def test_every_status_has_words() -> None:
    assert {*_NOT_REVIEWED, ReviewStatus.REVIEWED} == set(ReviewStatus)
