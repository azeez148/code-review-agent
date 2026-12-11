"""Integration tests: deliveries become installation, repository and PR state."""

import itertools
import json
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from review_agent.db.engine import create_session_factory, transaction
from review_agent.github.models import Installation, PullRequest, Repository
from review_agent.main import create_app
from review_agent.runs.models import OutboxMessage, ReviewRun
from review_agent.webhooks.handlers import ProcessingResult, process_delivery
from review_agent.webhooks.intake import Delivery, record_delivery
from review_agent.webhooks.models import WebhookDelivery
from review_agent.webhooks.signature import compute_signature
from tests.conftest import TEST_BOT_LOGIN, TEST_WEBHOOK_SECRET, GitHubSettingsFactory
from tests.payloads import (
    BASE_REPO,
    FORK_REPO,
    INSTALLATION_ID,
    installation_event,
    installation_repositories_event,
    pull_request_event,
)

pytestmark = pytest.mark.integration

_delivery_ids = itertools.count(1)


@pytest.fixture
def factory(migrated_engine: Engine) -> sessionmaker[Session]:
    return create_session_factory(migrated_engine)


def deliver(
    factory: sessionmaker[Session],
    event: str,
    payload: dict[str, Any],
    allowed: tuple[str, ...] = (),
) -> ProcessingResult:
    """Record then process a delivery, as the endpoint does."""
    delivery = Delivery(delivery_id=f"d-{next(_delivery_ids)}", event=event, payload=payload)
    record_delivery(factory, delivery, bot_login=TEST_BOT_LOGIN)
    return process_delivery(factory, delivery, review_repositories=allowed)


def one(factory: sessionmaker[Session], model: type[Any]) -> Any:
    with transaction(factory) as session:
        return session.scalars(select(model)).one()


def all_rows(factory: sessionmaker[Session], model: type[Any]) -> list[Any]:
    with transaction(factory) as session:
        return list(session.scalars(select(model)))


# --- installation ------------------------------------------------------------


def test_installation_created_mirrors_the_account_and_its_repositories(
    factory: sessionmaker[Session],
) -> None:
    result = deliver(factory, "installation", installation_event())

    assert result == ProcessingResult("processed")
    installation = one(factory, Installation)
    assert (installation.github_installation_id, installation.account_login) == (
        INSTALLATION_ID,
        "acme",
    )
    repository = one(factory, Repository)
    assert (repository.github_repo_id, repository.full_name, repository.is_private) == (
        2001,
        "acme/widgets",
        True,
    )
    assert one(factory, WebhookDelivery).status == "processed"


def test_replaying_the_same_installation_event_changes_nothing(
    factory: sessionmaker[Session],
) -> None:
    deliver(factory, "installation", installation_event())
    deliver(factory, "installation", installation_event())  # new delivery ID, same snapshot

    assert len(all_rows(factory, Installation)) == 1
    assert len(all_rows(factory, Repository)) == 1


def test_suspend_and_unsuspend_follow_the_snapshot(factory: sessionmaker[Session]) -> None:
    deliver(factory, "installation", installation_event())
    deliver(
        factory,
        "installation",
        installation_event("suspend", suspended_at="2026-12-03T09:00:00Z"),
    )
    assert one(factory, Installation).suspended_at is not None

    deliver(factory, "installation", installation_event("unsuspend"))
    assert one(factory, Installation).suspended_at is None


def test_uninstall_is_a_soft_delete(factory: sessionmaker[Session]) -> None:
    deliver(factory, "installation", installation_event())

    deliver(factory, "installation", installation_event("deleted"))

    installation = one(factory, Installation)
    assert installation.deleted_at is not None
    assert len(all_rows(factory, Repository)) == 1  # kept until a deliberate purge


# --- installation_repositories ------------------------------------------------


def test_removed_repositories_are_soft_deleted_and_can_return(
    factory: sessionmaker[Session],
) -> None:
    deliver(factory, "installation", installation_event())

    deliver(
        factory, "installation_repositories", installation_repositories_event(removed=[BASE_REPO])
    )
    assert one(factory, Repository).removed_at is not None

    deliver(
        factory, "installation_repositories", installation_repositories_event(added=[BASE_REPO])
    )
    assert one(factory, Repository).removed_at is None


# --- pull_request -------------------------------------------------------------


def test_opened_pr_is_recorded_with_its_snapshot(factory: sessionmaker[Session]) -> None:
    deliver(factory, "installation", installation_event())

    result = deliver(factory, "pull_request", pull_request_event(draft=True))

    assert result == ProcessingResult("processed")
    pr = one(factory, PullRequest)
    assert (pr.number, pr.state, pr.is_draft, pr.is_fork, pr.head_sha) == (
        7,
        "open",
        True,
        False,
        "b" * 40,
    )
    assert one(factory, Repository).default_branch == "main"


def test_fork_and_bot_authored_prs_are_flagged(factory: sessionmaker[Session]) -> None:
    deliver(factory, "installation", installation_event())

    deliver(
        factory,
        "pull_request",
        pull_request_event(
            head_repo=FORK_REPO,
            author={"id": 49699333, "login": "dependabot[bot]", "type": "Bot"},
        ),
    )

    pr = one(factory, PullRequest)
    assert pr.is_fork is True
    assert pr.author_type == "Bot"


def test_a_newer_push_updates_the_head_and_updated_at(factory: sessionmaker[Session]) -> None:
    deliver(factory, "installation", installation_event())
    deliver(factory, "pull_request", pull_request_event(updated_at="2026-12-03T10:00:00Z"))
    first_updated = one(factory, PullRequest).updated_at

    deliver(
        factory,
        "pull_request",
        pull_request_event(
            action="synchronize", head_sha="c" * 40, updated_at="2026-12-03T10:05:00Z"
        ),
    )

    pr = one(factory, PullRequest)
    assert pr.head_sha == "c" * 40
    assert pr.updated_at > first_updated  # raw-SQL upsert sets updated_at explicitly


def test_an_older_event_arriving_late_cannot_move_the_pr_back(
    factory: sessionmaker[Session],
) -> None:
    deliver(factory, "installation", installation_event())
    deliver(
        factory,
        "pull_request",
        pull_request_event(
            action="synchronize", head_sha="c" * 40, updated_at="2026-12-03T10:05:00Z"
        ),
    )

    result = deliver(
        factory,
        "pull_request",
        pull_request_event(action="opened", head_sha="b" * 40, updated_at="2026-12-03T10:00:00Z"),
    )

    assert result == ProcessingResult("processed")  # handled, deliberately not applied
    assert one(factory, PullRequest).head_sha == "c" * 40


def test_closed_and_merged_pr(factory: sessionmaker[Session]) -> None:
    deliver(factory, "installation", installation_event())
    deliver(factory, "pull_request", pull_request_event())

    deliver(
        factory,
        "pull_request",
        pull_request_event(
            action="closed", state="closed", merged=True, updated_at="2026-12-03T11:00:00Z"
        ),
    )

    pr = one(factory, PullRequest)
    assert (pr.state, pr.merged) == ("closed", True)


def test_pr_for_an_unknown_installation_fails_and_stays_replayable(
    factory: sessionmaker[Session],
) -> None:
    result = deliver(factory, "pull_request", pull_request_event())

    assert result == ProcessingResult("failed", "unknown_installation")
    delivery = one(factory, WebhookDelivery)
    assert (delivery.status, delivery.error_type) == ("failed", "unknown_installation")
    assert delivery.payload is not None  # kept, so it can be replayed later
    assert all_rows(factory, PullRequest) == []


def test_pr_for_a_deleted_installation_is_ignored(factory: sessionmaker[Session]) -> None:
    deliver(factory, "installation", installation_event())
    deliver(factory, "installation", installation_event("deleted"))

    result = deliver(factory, "pull_request", pull_request_event())

    assert result == ProcessingResult("ignored")
    assert all_rows(factory, PullRequest) == []


def test_invalid_payload_fails_without_partial_writes_or_logged_content(
    factory: sessionmaker[Session], capsys: pytest.CaptureFixture[str]
) -> None:
    deliver(factory, "installation", installation_event())
    payload = pull_request_event()
    payload["pull_request"]["head"]["sha"] = "not-a-sha PAYLOAD-CONTENT-MARKER"

    result = deliver(factory, "pull_request", payload)

    assert result == ProcessingResult("failed", "payload_invalid")
    assert all_rows(factory, PullRequest) == []
    output = capsys.readouterr().out
    assert "pull_request.head.sha" in output  # where it failed...
    assert "PAYLOAD-CONTENT-MARKER" not in output  # ...but never what it contained


# --- losing access -------------------------------------------------------------


@pytest.mark.parametrize("started", [True, False])
@pytest.mark.parametrize(
    ("event", "payload"),
    [
        ("installation", installation_event("deleted")),
        ("installation", installation_event("suspend", suspended_at="2026-12-03T09:00:00Z")),
        ("installation_repositories", installation_repositories_event(removed=[BASE_REPO])),
    ],
    ids=["uninstalled", "suspended", "repository-removed"],
)
def test_losing_access_cancels_active_runs(
    factory: sessionmaker[Session], event: str, payload: dict[str, Any], started: bool
) -> None:
    deliver(factory, "installation", installation_event())
    deliver(factory, "pull_request", pull_request_event(), allowed=("acme/widgets",))
    if started:
        with transaction(factory) as session:
            run = session.scalars(select(ReviewRun)).one()
            run.status, run.started_at = "running", func.now()

    deliver(factory, event, payload)

    assert one(factory, ReviewRun).status == "cancelled"
    topics = [row.topic for row in all_rows(factory, OutboxMessage)]
    assert topics == (["review_run", "close_check"] if started else ["review_run"])


def test_removing_another_repository_keeps_the_run(factory: sessionmaker[Session]) -> None:
    deliver(factory, "installation", installation_event())
    deliver(factory, "pull_request", pull_request_event(), allowed=("acme/widgets",))

    deliver(
        factory, "installation_repositories", installation_repositories_event(removed=[FORK_REPO])
    )

    assert one(factory, ReviewRun).status == "queued"


# --- end to end through HTTP --------------------------------------------------


@pytest.fixture
def client(
    migrated_engine: Engine, postgres_url: str, github_settings: GitHubSettingsFactory
) -> Iterator[TestClient]:
    with TestClient(create_app(github_settings(postgres_url))) as test_client:
        yield test_client


def post(client: TestClient, event: str, payload: dict[str, Any], delivery_id: str) -> Any:
    body = json.dumps(payload).encode()
    return client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Event": event,
            "X-GitHub-Delivery": delivery_id,
            "X-Hub-Signature-256": compute_signature(TEST_WEBHOOK_SECRET, body),
            "Content-Type": "application/json",
        },
    )


def test_end_to_end_installation_then_pr_through_the_endpoint(
    client: TestClient, factory: sessionmaker[Session]
) -> None:
    assert post(client, "installation", installation_event(), "e2e-1").status_code == 202
    assert post(client, "pull_request", pull_request_event(), "e2e-2").status_code == 202

    assert one(factory, PullRequest).number == 7
    statuses = {row.delivery_id: row.status for row in all_rows(factory, WebhookDelivery)}
    assert statuses == {"e2e-1": "processed", "e2e-2": "processed"}


def test_endpoint_applies_the_allowlist_from_settings(
    migrated_engine: Engine,
    factory: sessionmaker[Session],
    postgres_url: str,
    github_settings: GitHubSettingsFactory,
) -> None:
    settings = github_settings(postgres_url, review_repositories="Acme/Widgets")
    with TestClient(create_app(settings)) as client:
        post(client, "installation", installation_event(), "allow-1")
        post(client, "pull_request", pull_request_event(), "allow-2")

    assert one(factory, ReviewRun).status == "queued"
