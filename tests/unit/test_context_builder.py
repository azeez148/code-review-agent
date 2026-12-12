"""Unit tests for choosing the code a reviewer sees."""

import dataclasses
import difflib
import random

import pytest

from review_agent.context.builder import (
    AROUND_LINES,
    CLOSE_LINES,
    DroppedFile,
    DropReason,
    FileContext,
    SourceFile,
    build_context,
    estimate_tokens,
)
from review_agent.scope.files import ReviewFile
from review_agent.scope.patch import parse_patch


def source(path: str, old: list[str], new: list[str]) -> SourceFile:
    """A file changed from ``old`` to ``new``, with the patch GitHub would show."""
    diff = list(difflib.unified_diff(old, new, lineterm="", n=3))[2:]
    file = ReviewFile(path, "python", "sha", parse_patch("\n".join(diff)))
    text = "".join(f"{line}\n" for line in new)
    return SourceFile(file, text.encode())


def lines(count: int, name: str = "line") -> list[str]:
    """Numbered placeholder lines."""
    return [f"{name} {number}" for number in range(1, count + 1)]


def only(context_files: tuple[FileContext, ...]) -> FileContext:
    """The single file shown."""
    (file,) = context_files
    return file


def test_a_small_file_is_shown_whole_with_its_changes() -> None:
    old = ["a", "b", "c", "d"]
    new = ["a", "B", "c", "d", "e"]

    context = build_context([source("x.py", old, new)])

    file = only(context.files)
    assert file.whole
    assert file.render() == "\n".join(
        [
            "     1  | a",
            "       -| b",
            "     2 +| B",
            "     3  | c",
            "     4  | d",
            "     5 +| e",
        ]
    )
    assert context.dropped == ()
    assert not context.is_partial
    assert context.tokens == file.tokens


def test_removed_lines_keep_their_place() -> None:
    old = [*lines(10), "end 1", "end 2"]
    new = lines(10)
    new.pop(4)

    file = only(build_context([source("x.py", old, new)]).files)

    rendered = file.render().splitlines()
    assert "       -| line 5" in rendered
    assert rendered.index("       -| line 5") == rendered.index("     4  | line 4") + 1
    assert rendered[-2:] == ["       -| end 1", "       -| end 2"]


def test_a_removal_without_surrounding_lines() -> None:
    new = lines(10)
    file = source("x.py", [*new[:3], "gone", *new[3:]], new)
    patch = "@@ -4 +3,0 @@\n-gone"
    file = SourceFile(ReviewFile("x.py", "python", "sha", parse_patch(patch)), file.content)

    rendered = only(build_context([file]).files).render().splitlines()

    assert rendered[3:5] == ["       -| gone", "     4  | line 4"]


def test_a_long_file_is_shown_in_excerpts() -> None:
    old = lines(1000)
    new = old.copy()
    new[499] = "changed"
    new[509] = "changed too"

    file = only(build_context([source("x.py", old, new)]).files)

    assert not file.whole
    ((first, *_, last),) = file.excerpts
    assert (first.number, last.number) == (500 - AROUND_LINES, 510 + AROUND_LINES)


def test_far_apart_changes_get_separate_excerpts() -> None:
    old = lines(1000)
    new = old.copy()
    new[99] = "changed"
    new[899] = "changed too"

    file = only(build_context([source("x.py", old, new)]).files)

    assert len(file.excerpts) == 2
    assert "\n     ...\n" in file.render()


def test_coverage_comes_before_depth() -> None:
    def big(path: str) -> SourceFile:
        old = lines(1000, path)
        new = old.copy()
        new[500] = "changed"
        return source(path, old, new)

    files = [big("a.py"), big("b.py"), big("c.py")]
    nothing = build_context(files, max_tokens=1).dropped
    assert {file.reason for file in nothing} == {DropReason.OVER_BUDGET}
    smallest = next(n for n in range(1, 10_000) if build_context(files[:1], max_tokens=n).files)
    budget = 3 * smallest + smallest // 2  # all three, but no room to widen any

    context = build_context(files, max_tokens=budget)

    assert [file.path for file in context.files] == ["a.py", "b.py", "c.py"]
    assert all(len(file.excerpts[0]) == 2 * CLOSE_LINES + 2 for file in context.files)
    assert context.tokens <= budget


def test_what_does_not_fit_is_listed() -> None:
    files = [source(f"{name}.py", ["a"], ["b"]) for name in "abc"]
    one = build_context(files[:1]).tokens

    context = build_context(files, max_tokens=2 * one)

    assert [file.path for file in context.files] == ["a.py", "b.py"]
    assert context.dropped == (DroppedFile("c.py", DropReason.OVER_BUDGET),)
    assert context.is_partial


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (DropReason.TOO_LARGE, DropReason.TOO_LARGE),
        (DropReason.MISSING, DropReason.MISSING),
        (b"a\nb\xff\n", DropReason.NOT_TEXT),
        (b"a\nb\0\n", DropReason.NOT_TEXT),
        (b"a\nB\n", DropReason.MISMATCH),
        (b"a\n", DropReason.MISMATCH),
    ],
)
def test_unusable_contents_are_dropped(content: bytes | DropReason, reason: DropReason) -> None:
    file = source("x.py", ["a", "x"], ["a", "b"])

    context = build_context([dataclasses.replace(file, content=content)])

    assert context.files == ()
    assert context.dropped == (DroppedFile("x.py", reason),)


def test_secrets_are_hidden_without_moving_lines() -> None:
    key = "gh" + "p_" + "a" * 36
    old = ["a", f"OLD = '{key}'", "c"]
    new = ["a", "b", "c", f"TOKEN = '{key}'", "e"]

    file = only(build_context([source("x.py", old, new)]).files)

    assert key not in file.render()
    assert "     4 +| TOKEN = '[REDACTED]'" in file.render().splitlines()
    assert "       -| OLD = '[REDACTED]'" in file.render().splitlines()
    assert file.redacted_lines == 2


def test_windows_line_ends_and_a_byte_order_mark() -> None:
    content = "\ufeffa\r\nb\r\n".encode()
    patch = "@@ -1,2 +1,2 @@\n \ufeffa\r\n-x\r\n+b\r"

    file = SourceFile(ReviewFile("x.py", "python", "sha", parse_patch(patch)), content)

    assert only(build_context([file]).files).render().splitlines() == [
        "     1  | a",
        "       -| x",
        "     2 +| b",
    ]


def test_the_same_input_gives_the_same_context() -> None:
    rng = random.Random(4)  # noqa: S311
    files = []
    for index in range(30):
        old = lines(rng.randint(1, 600), f"f{index}")
        new = [line if rng.random() > 0.05 else "changed" for line in old]
        new.append("added")
        files.append(source(f"dir/{index:02}.py", old, new))
    budget = rng.randint(1_000, 20_000)
    expected = build_context(files, max_tokens=budget)

    for _ in range(5):
        rng.shuffle(files)
        assert build_context(files, max_tokens=budget) == expected
    assert expected.tokens <= budget
    shown = {file.path for file in expected.files}
    assert shown | {file.path for file in expected.dropped} == {f.file.path for f in files}


def test_estimates_round_up() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd") == 2
    assert estimate_tokens("é") == 1
