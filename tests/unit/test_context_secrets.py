"""Unit tests for replacing secrets in code.

Fake secrets are assembled from pieces so secret scanners don't flag this file.
"""

import time

import pytest

from review_agent.context.secrets import redact_lines

HIDDEN = "[REDACTED]"


def one(line: str) -> str:
    """The line after redaction."""
    (result,), _ = redact_lines([line])
    return result


@pytest.mark.parametrize(
    "secret",
    [
        "gh" + "p_" + "a1" * 18,
        "github" + "_pat_" + "B2" * 15,
        "sk" + "-ant-" + "c3" * 15,
        "AIza" + "d" * 35,
        "AQ" + "." + "d4" * 24,
        "AKIA" + "ABCDEFGH" * 2,
        "xox" + "b-" + "1234-5678-abcdef",
        "sk" + "_live_" + "e" * 24,
        "eyJ" + "x" * 12 + ".eyJ" + "y" * 12 + "." + "z" * 12,
    ],
)
def test_known_secret_shapes_are_replaced(secret: str) -> None:
    assert one(f"    call({secret!r})  # note") == f"    call('{HIDDEN}')  # note"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ('password = "hunter2hunter2"', f'password = "{HIDDEN}"'),
        ('DB_PASSWORD="s3cr3t-value"', f'DB_PASSWORD="{HIDDEN}"'),
        ("  apiKey: 'abcdefgh1234',", f"  apiKey: '{HIDDEN}',"),
        ('{"client_secret": "0123456789"}', f'{{"client_secret": "{HIDDEN}"}}'),
        ('token := "abcdefghij"', f'token := "{HIDDEN}"'),
        ("url = 'postgres://app:pa55word@db/x'", f"url = 'postgres://{HIDDEN}@db/x'"),
    ],
)
def test_values_given_to_secret_names_are_replaced(line: str, expected: str) -> None:
    assert one(line) == expected


@pytest.mark.parametrize(
    "line",
    [
        "token = request.headers['Authorization']",
        'password = os.environ["DB_PASSWORD"]',
        'secret_name: str = "default"',
        'tokens = "short"',
        "def rotate_api_key(key: str) -> None:",
        "const answer = 42;",
        "",
    ],
)
def test_ordinary_code_is_kept(line: str) -> None:
    assert one(line) == line


def test_a_private_key_is_replaced_line_by_line() -> None:
    lines = [
        "KEY = '''",
        "-----BEGIN " + "RSA PRIVATE KEY-----",
        "MIIEow" + "IBAAKCAQEA",
        "abcdef",
        "-----END " + "RSA PRIVATE KEY-----",
        "'''",
    ]

    result, changed = redact_lines(lines)

    assert result == ("KEY = '''", HIDDEN, HIDDEN, HIDDEN, HIDDEN, "'''")
    assert changed == 4


def test_an_unfinished_key_hides_the_rest() -> None:
    result, changed = redact_lines(["a", "-----BEGIN " + "PRIVATE KEY-----", "b", "c"])

    assert result == ("a", HIDDEN, HIDDEN, HIDDEN)
    assert changed == 3


def test_line_count_never_changes() -> None:
    lines = ["x", "secret = 'abcdefghijk'", "", "\r", "y"]

    result, changed = redact_lines(lines)

    assert len(result) == len(lines)
    assert changed == 1


@pytest.mark.parametrize(
    "line",
    [
        "password" * 30_000,
        "password='" + "a" * 250_000,
        "-----BEGIN " + "A " * 100_000,
        "x" * 250_000,
        "eyJ" + "a." * 120_000,
    ],
)
def test_long_lines_are_quick(line: str) -> None:
    started = time.thread_time()

    one(line)

    assert time.thread_time() - started < 1
