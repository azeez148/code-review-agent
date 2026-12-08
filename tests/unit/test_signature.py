"""Unit tests for webhook signature verification."""

import pytest

from review_agent.webhooks.signature import compute_signature, is_valid_signature

SECRET = "s3cret-for-tests-" + "a" * 20
BODY = b'{"action":"opened","number":1}'


def test_github_style_signature_is_accepted() -> None:
    assert is_valid_signature(SECRET, BODY, compute_signature(SECRET, BODY))


def test_known_vector() -> None:
    # Independent check of the format against a fixed input, so a refactor that changes
    # the algorithm or encoding cannot pass by agreeing with itself.
    assert compute_signature("It's a Secret to Everybody", b"Hello, World!") == (
        "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17"
    )


def test_a_changed_body_is_rejected() -> None:
    signature = compute_signature(SECRET, BODY)

    assert not is_valid_signature(SECRET, BODY + b" ", signature)


def test_a_signature_made_with_another_secret_is_rejected() -> None:
    assert not is_valid_signature(SECRET, BODY, compute_signature("other-secret", BODY))


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "sha256=",
        "sha1=" + "0" * 40,  # GitHub's legacy header format is not accepted
        "sha256=" + "0" * 64,
        "sha256=" + "é" * 64,  # non-ASCII must not raise, just fail
    ],
)
def test_missing_or_malformed_signatures_are_rejected(header: str | None) -> None:
    assert not is_valid_signature(SECRET, BODY, header)
