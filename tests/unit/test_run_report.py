"""Unit tests for the text of a check."""

import pytest

from review_agent.config.repository import DEFAULT_CONFIG, LoadedConfig, RepositoryConfig
from review_agent.context.builder import DropReason, ReviewContext, SourceFile, build_context
from review_agent.github.changes import ChangedFile, Comparison
from review_agent.runs.preparation import PreparedReview
from review_agent.runs.report import _REASONS, MAX_LISTED, code_span, describe
from review_agent.scope.files import ReviewScope, SkipReason, select_files

DEFAULTS = LoadedConfig(DEFAULT_CONFIG, "defaults")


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

    assert output.title == "No AI review yet: 1 file ready, 1 left out"
    assert "No AI has read this code yet" in output.summary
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
    assert (output.title == "Reviews are switched off") is not enabled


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
