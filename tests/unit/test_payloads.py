"""Unit tests for GitHub payload models: validation, ignored extras, fork detection."""

import pytest
from pydantic import ValidationError

from review_agent.github.payloads import PullRequestEvent
from tests.payloads import FORK_REPO, pull_request_event


def test_a_documented_pull_request_payload_parses_and_ignores_extra_fields() -> None:
    event = PullRequestEvent.model_validate(pull_request_event())

    assert event.pull_request.number == 7
    assert event.pull_request.updated_at.tzinfo is not None
    assert event.pull_request.is_fork is False


def test_a_pr_from_another_repository_is_a_fork() -> None:
    event = PullRequestEvent.model_validate(pull_request_event(head_repo=FORK_REPO))

    assert event.pull_request.is_fork is True


def test_a_pr_whose_head_repository_was_deleted_counts_as_a_fork() -> None:
    event = PullRequestEvent.model_validate(pull_request_event(head_repo=None))

    assert event.pull_request.is_fork is True


@pytest.mark.parametrize(
    "head_sha", ["b" * 39, "B" * 40, "b" * 41, "g" * 40, "b" * 40 + "; DROP TABLE"]
)
def test_malformed_commit_shas_are_rejected(head_sha: str) -> None:
    with pytest.raises(ValidationError):
        PullRequestEvent.model_validate(pull_request_event(head_sha=head_sha))


def test_sha256_repository_commit_ids_are_accepted() -> None:
    event = PullRequestEvent.model_validate(pull_request_event(head_sha="c" * 64))

    assert event.pull_request.head.sha == "c" * 64


def test_unknown_pr_state_is_rejected() -> None:
    payload = pull_request_event()
    payload["pull_request"]["state"] = "merged"

    with pytest.raises(ValidationError):
        PullRequestEvent.model_validate(payload)
