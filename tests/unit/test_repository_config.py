"""Unit tests for a repository's own settings."""

import time

import pytest

from review_agent.config.repository import (
    DEFAULT_CONFIG,
    MAX_CONFIG_BYTES,
    LoadedConfig,
    RepositoryConfig,
    load_config,
    too_large,
)


def problem_with(content: bytes) -> str:
    """The problem reported for an invalid file, which must fall back to the defaults."""
    loaded = load_config(content)
    assert (loaded.source, loaded.config) == ("invalid", DEFAULT_CONFIG), loaded
    assert loaded.problem is not None
    return loaded.problem


def test_defaults_review_everything() -> None:
    assert DEFAULT_CONFIG.enabled is True
    assert DEFAULT_CONFIG.ignore == ()


@pytest.mark.parametrize("content", [None, b"", b"# only a comment\n"])
def test_no_settings_means_the_defaults(content: bytes | None) -> None:
    assert load_config(content) == LoadedConfig(DEFAULT_CONFIG, "defaults")


def test_a_full_file() -> None:
    content = b'\xef\xbb\xbfversion: 1\r\nenabled: false\r\nignore:\r\n - "*.py"\r\n - docs/\r\n'

    assert load_config(content) == LoadedConfig(
        RepositoryConfig(version=1, enabled=False, ignore=("*.py", "docs/")), "file"
    )


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b"version: 1\ningore: []", "ingore"),
        (b"enabled: false", "version"),
        (b"version: 2", "version"),
        (b"version: true", "version"),
        (b"version: 1.0", "version"),
        (b"version: '1'", "version"),
        (b"version: 1\nenabled: 'false'", "enabled"),
        (b"version: 1\nenabled: 0", "enabled"),
        (b"version: 1\nignore: docs/", "ignore"),
        (b"version: 1\nignore: [5]", "ignore.0"),
        (b"version: 1\nignore: ['']", "ignore.0"),
        (b"version: 1\nignore: ['!keep.py']", "not supported"),
        (b'version: 1\nignore: ["a\\nb"]', "printable"),
        (b"version: 1\nignore: ['" + b"x" * 201 + b"']", "ignore.0"),
        (b"version: 1\nignore: [" + b"x," * 101 + b"]", "ignore"),
        (b"- version", "must contain settings"),
        (b"hello", "must contain settings"),
        (b"version: 1\n1: 2", "1"),
    ],
)
def test_wrong_settings_are_explained(content: bytes, expected: str) -> None:
    assert expected in problem_with(content)


def test_yaml_mistakes_name_the_line() -> None:
    assert "line 2" in problem_with(b"version: 1\n enabled: true\n")
    assert "appears twice" in problem_with(b"version: 1\nenabled: true\nenabled: false\n")


@pytest.mark.parametrize(
    "content",
    [
        b"\xff\xfe",
        b"version: 1\x00",
        b"[" * 10_000,
        b"a: " * 5_000,
        b"version: 1\n? [a]\n: b",
        b"version: 2026-99-99",
        b"version: " + b"9" * 5_000,
        b"version: 1\n---\nversion: 1",
        b"%YAML 9.9\n---\nversion: 1\n...\n%",
        b"version: !!bool maybe",
        b"version: !!int ''",
        b"version: !!timestamp soon",
        b"0x" + b"f" * 5_000 + b": 1\nversion: 1",
        b"version: 0x" + b"f" * 5_000,
        b"version: !!binary '%%%'",
        b"version: !!python/object/apply:os.system ['echo hacked']",
        b"version: !!python/name:os.system",
    ],
)
def test_hostile_files_are_only_ever_invalid(content: bytes) -> None:
    problem_with(content)


@pytest.mark.parametrize(
    "content",
    [
        b"version: &v 1\nenabled: *v",
        b"version: 1\nignore: &a [x, *a]",
        b"a: &a [x,x]\nb: &b [*a,*a,*a,*a,*a]\nc: &c [*b,*b,*b,*b,*b]\nversion: 1",
        b"base: &b {version: 1}\n<<: *b",
    ],
)
def test_aliases_are_refused(content: bytes) -> None:
    assert "aliases" in problem_with(content)


@pytest.mark.parametrize("filler", [b"#", b"[", b"- ", b"a: 1\n", b"'", b"{a: "])
def test_the_largest_file_is_read_quickly(filler: bytes) -> None:
    content = (filler * MAX_CONFIG_BYTES)[:MAX_CONFIG_BYTES]
    started = time.perf_counter()

    load_config(content)

    assert time.perf_counter() - started < 5


def test_the_size_is_limited() -> None:
    padding = b"version: 1\n#"
    assert load_config(padding.ljust(MAX_CONFIG_BYTES, b"x")).source == "file"
    assert load_config(padding.ljust(MAX_CONFIG_BYTES + 1, b"x")) == too_large()
    assert too_large().problem == "the file is larger than 16 KB"


def test_problems_stay_short() -> None:
    assert len(problem_with(b"version: 1\n" + b"k" * 900 + b": 1")) <= 200
