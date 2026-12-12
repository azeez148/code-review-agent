"""Unit tests for reading patches."""

import difflib
import random

import pytest

from review_agent.scope.patch import LineKind, MalformedPatchError, PatchLine, parse_patch

C, A, R = LineKind.CONTEXT, LineKind.ADDED, LineKind.REMOVED


def lines(patch: str) -> list[PatchLine]:
    return [line for hunk in parse_patch(patch) for line in hunk.lines]


def test_lines_are_numbered_as_in_the_new_file() -> None:
    patch = "@@ -10,4 +12,4 @@ def f():\n keep\n-old\n+new\n last\n-gone\n+back"

    assert lines(patch) == [
        PatchLine(C, 12, "keep"),
        PatchLine(R, None, "old"),
        PatchLine(A, 13, "new"),
        PatchLine(C, 14, "last"),
        PatchLine(R, None, "gone"),
        PatchLine(A, 15, "back"),
    ]


def test_each_hunk_starts_at_its_own_line() -> None:
    patch = "@@ -1 +1 @@\n-a\n+b\n@@ -50,0 +51,2 @@\n+x\n+y\n"

    hunks = parse_patch(patch)

    assert [[line.number for line in hunk.lines] for hunk in hunks] == [[None, 1], [51, 52]]


def test_a_line_that_looks_like_a_header_is_just_a_line() -> None:
    patch = "@@ -1,2 +1,3 @@\n a\n+@@ -1 +900 @@\n \n"
    disguised = "@@ -1,1 +1,2 @@\n a\n+@@ -5,5 +5,5 @@\n"

    assert lines(patch)[1:] == [PatchLine(A, 2, "@@ -1 +900 @@"), PatchLine(C, 3, "")]
    assert [line.number for line in lines(disguised)] == [1, 2]


def test_missing_final_newline_notes_are_not_lines() -> None:
    patch = (
        "@@ -1 +1 @@\n-a\n\\ No newline at end of file\n+b\n\\ No newline at end of file\n"
        "@@ -9 +9 @@\n-c\n+d"
    )

    assert [line.number for line in lines(patch)] == [None, 1, None, 9]


@pytest.mark.parametrize("odd", ["\x0c", "\x0b", "\x1c", "\x85", "\u2028", "\r"])
def test_unusual_characters_do_not_shift_line_numbers(odd: str) -> None:
    patch = f"@@ -0,0 +1,2 @@\n+one{odd}still one\n+two"

    assert lines(patch) == [PatchLine(A, 1, f"one{odd}still one"), PatchLine(A, 2, "two")]


def test_an_empty_unchanged_line_may_lack_its_space() -> None:
    assert [line.number for line in lines("@@ -1,2 +1,3 @@\n a\n\n+b")] == [1, 2, 3]


@pytest.mark.parametrize(
    "patch",
    [
        "",
        "\n",
        "not a patch",
        "@@ -1,2 +1,2 @@\n a",  # cut off
        "@@ -1 +1 @@\n-a\n+b\nrubbish",
        "@@ -1,1 +1,1 @@\n+a\n+b",  # more added lines than announced
        "@@ -1,1 +1,1 @@\n?a",
        "@@ -x +y @@\n a",
        "@@ -1 +" + "9" * 5000 + " @@\n a",
    ],
)
def test_patches_that_cannot_be_trusted_are_rejected(patch: str) -> None:
    with pytest.raises(MalformedPatchError):
        parse_patch(patch)


@pytest.mark.parametrize("seed", range(50))
def test_every_number_points_at_the_same_text_in_the_new_file(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311
    old = [rng.choice(["", "a", "b", "+c", "-d", "@@ -1 +1 @@"]) for _ in range(60)]
    new = [line for line in old if rng.random() > 0.15]
    for _ in range(8):
        new.insert(rng.randrange(len(new) + 1), rng.choice(["", "x", "+y", "\\ z"]))
    patch = "\n".join(list(difflib.unified_diff(old, new, lineterm=""))[2:])

    for line in lines(patch):
        if line.number is not None:
            assert new[line.number - 1] == line.text
