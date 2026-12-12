"""Unit tests for choosing which files to review."""

import time

import pytest

from review_agent.github.changes import ChangedFile, Comparison
from review_agent.scope.files import ReviewScope, SkipReason, is_ignored, select_files

PATCH = "@@ -1,2 +1,2 @@\n keep\n-old\n+new"


def changed(
    path: str, status: str = "modified", patch: str | None = PATCH, blob: str | None = "b1"
) -> ChangedFile:
    return ChangedFile(path, status, blob, patch, None)


def select(
    *files: ChangedFile, truncated: bool = False, ignore: tuple[str, ...] = (), max_files: int = 50
) -> ReviewScope:
    return select_files(Comparison(files, truncated), ignore=ignore, max_files=max_files)


def reason_for(file: ChangedFile, ignore: tuple[str, ...] = ()) -> SkipReason | None:
    scope = select(file, ignore=ignore)
    assert len(scope.files) + len(scope.skipped) == 1  # never lost, never counted twice
    return scope.skipped[0].reason if scope.skipped else None


def test_a_file_to_review_knows_its_lines() -> None:
    (file,) = select(changed("src/app.py")).files

    assert (file.path, file.language, file.blob_sha) == ("src/app.py", "python", "b1")
    assert file.eligible_lines == {1, 2}
    assert file.added_lines == {2}


@pytest.mark.parametrize(
    ("path", "language"),
    [
        ("a.py", "python"),
        ("a.pyi", "python"),
        ("A.PY", "python"),
        ("a.ts", "typescript"),
        ("a.component.tsx", "typescript"),
        ("a.mjs", "javascript"),
        ("a.jsx", "javascript"),
    ],
)
def test_supported_languages(path: str, language: str) -> None:
    (file,) = select(changed(path)).files
    assert file.language == language


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("README.md", SkipReason.UNSUPPORTED),
        ("Dockerfile", SkipReason.UNSUPPORTED),
        (".py", SkipReason.UNSUPPORTED),
        ("uv.lock", SkipReason.UNSUPPORTED),
        ("package-lock.json", SkipReason.UNSUPPORTED),
        ("web/node_modules/x/index.js", SkipReason.VENDORED),
        ("Vendor/x.py", SkipReason.VENDORED),
        ("web/dist/app.js", SkipReason.GENERATED),
        ("jquery.min.js", SkipReason.GENERATED),
        ("api/users_pb2.py", SkipReason.GENERATED),
        ("vendor.py", None),  # a file, not the folder
        ("src/distance/x.py", None),
        ("src/builder.py", None),
    ],
)
def test_paths_that_are_skipped(path: str, reason: SkipReason | None) -> None:
    assert reason_for(changed(path)) is reason


@pytest.mark.parametrize(
    ("file", "reason"),
    [
        (changed("a.py", "removed"), SkipReason.DELETED),
        (changed("a.py", "renamed", patch=None), SkipReason.NO_CHANGES),
        (changed("a.py", "renamed"), None),
        (changed("a.py", "added", patch=None), SkipReason.NO_PATCH),
        (changed("a.py", patch="rubbish"), SkipReason.UNREADABLE),
        (changed("a.py", blob=None), SkipReason.UNREADABLE),
        (changed("a.py", patch="@@ -1,2 +0,0 @@\n-a\n-b"), SkipReason.NO_CHANGES),
    ],
)
def test_changes_that_cannot_be_reviewed(file: ChangedFile, reason: SkipReason | None) -> None:
    assert reason_for(file) is reason


@pytest.mark.parametrize(
    ("path", "pattern", "ignored"),
    [
        ("a/b/x.gen.py", "*.gen.py", True),
        ("x.py", "*.gen.py", False),
        ("docs/a/b.py", "docs/", True),
        ("src/docs/b.py", "docs/", False),
        ("docs.py", "docs/", False),
        ("src/a/fixtures/x.py", "src/**/fixtures/*.py", True),
        ("src/fixtures/x.py", "src/**/fixtures/*.py", True),
        ("src/a/fixtures/deep/x.py", "src/**/fixtures/*.py", False),
        ("src/x.py", "/src/*.py", True),
        ("src/X.py", "src/x.py", False),
        ("a/b/c.py", "**/c.py", True),
        ("c.py", "**/c.py", True),
        ("a/b/c.py", "**/**/c.py", True),
        ("a/b/c/b/d.py", "a/**/b/*.py", True),
        ("a/b/c.py", "a/*.py", False),
        ("a/b.py", "a/b.py/c", False),
        ("a/b.py", "a/[bc].py", True),
    ],
)
def test_ignore_patterns(path: str, pattern: str, ignored: bool) -> None:
    assert is_ignored(path, [pattern]) is ignored
    assert reason_for(changed(path), (pattern,)) is (SkipReason.IGNORED if ignored else None)


@pytest.mark.parametrize(
    ("path", "pattern"),
    [
        ("x/" + "a" * 200 + ".py", "x/" + "*a" * 60 + "*b.py"),
        ("a" * 200 + ".py", "*a" * 60 + "*b.py"),
        ("a/" * 100 + "x.py", "**/a/" * 25 + "y.py"),
    ],
)
def test_no_pattern_can_keep_a_worker_busy(path: str, pattern: str) -> None:
    started = time.perf_counter()

    assert is_ignored(path, [pattern]) is False
    assert time.perf_counter() - started < 1


def test_files_beyond_the_limit_are_listed_in_a_stable_order() -> None:
    files = [changed(f"{name}.py") for name in "dbca"]

    for order in (files, files[::-1]):
        scope = select(*order, changed("README.md"), max_files=3)
        assert [f.path for f in scope.files] == ["a.py", "b.py", "c.py"]
        assert [(s.path, s.reason) for s in scope.skipped] == [
            ("README.md", SkipReason.UNSUPPORTED),
            ("d.py", SkipReason.TOO_MANY_FILES),
        ]


@pytest.mark.parametrize(
    ("file", "partial"),
    [
        (changed("a.py"), False),
        (changed("README.md"), False),
        (changed("a.py", "removed"), False),
        (changed("vendor/a.py"), False),
        (changed("a.py", patch=None), True),
        (changed("a.py", patch="rubbish"), True),
    ],
)
def test_only_missed_code_makes_a_review_partial(file: ChangedFile, partial: bool) -> None:
    assert select(file).is_partial is partial


def test_hitting_a_limit_makes_a_review_partial() -> None:
    assert select(changed("a.py"), truncated=True).is_partial
    assert select(changed("a.py"), changed("b.py"), max_files=1).is_partial


def test_a_pull_request_may_have_nothing_to_review() -> None:
    assert select() == ReviewScope((), (), truncated=False)
