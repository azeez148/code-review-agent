"""Integration tests: verified deliveries are recorded once, against real PostgreSQL."""

import json
import threading
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from review_agent.db.engine import create_session_factory, transaction
from review_agent.main import create_app
from review_agent.webhooks.intake import Delivery, IntakeOutcome, record_delivery
from review_agent.webhooks.models import WebhookDelivery
from review_agent.webhooks.signature import compute_signature
from tests.conftest import TEST_BOT_LOGIN, TEST_WEBHOOK_SECRET, GitHubSettingsFactory

pytestmark = pytest.mark.integration

URL = "/webhooks/github"


def pr_payload(sender: str = "octocat") -> dict[str, Any]:
    return {
        "action": "opened",
        "number": 7,
        "installation": {"id": 98765},
        "sender": {"login": sender, "type": "User"},
        "pull_request": {"title": "PAYLOAD-CONTENT-MARKER"},
    }


def post(
    client: TestClient, payload: dict[str, Any], *, event: str = "pull_request", delivery: str
) -> Any:
    body = json.dumps(payload).encode()
    return client.post(
        URL,
        content=body,
        headers={
            "X-GitHub-Event": event,
            "X-GitHub-Delivery": delivery,
            "X-Hub-Signature-256": compute_signature(TEST_WEBHOOK_SECRET, body),
            "Content-Type": "application/json",
        },
    )


@pytest.fixture
def client(
    migrated_engine: Engine, postgres_url: str, github_settings: GitHubSettingsFactory
) -> Iterator[TestClient]:
    with TestClient(create_app(github_settings(postgres_url))) as test_client:
        yield test_client


@pytest.fixture
def factory(migrated_engine: Engine) -> sessionmaker[Session]:
    return create_session_factory(migrated_engine)


def stored(factory: sessionmaker[Session]) -> list[WebhookDelivery]:
    with transaction(factory) as session:
        return list(session.scalars(select(WebhookDelivery).order_by(WebhookDelivery.id)))


def test_a_new_verified_delivery_is_recorded_and_accepted(
    client: TestClient, factory: sessionmaker[Session]
) -> None:
    response = post(client, pr_payload(), delivery="d-1")

    assert response.status_code == 202
    assert response.json() == {"status": "accepted"}
    [row] = stored(factory)
    assert (row.delivery_id, row.event, row.action) == ("d-1", "pull_request", "opened")
    assert row.github_installation_id == 98765
    assert row.payload == pr_payload()
    # Persist first, process second: this minimal payload is not a full PR snapshot, so
    # processing (Task 4) marks it failed, but it was still accepted and stored for replay.
    assert (row.status, row.error_type) == ("failed", "payload_invalid")


def test_a_redelivery_is_a_duplicate_and_changes_nothing(
    client: TestClient, factory: sessionmaker[Session]
) -> None:
    post(client, pr_payload(), delivery="d-1")

    response = post(client, pr_payload(), delivery="d-1")

    assert response.status_code == 200
    assert response.json() == {"status": "duplicate"}
    assert len(stored(factory)) == 1


def test_our_own_bot_activity_is_recorded_as_ignored(
    client: TestClient, factory: sessionmaker[Session]
) -> None:
    response = post(client, pr_payload(sender=TEST_BOT_LOGIN), delivery="d-bot")

    assert response.status_code == 202
    assert response.json() == {"status": "ignored"}
    assert stored(factory)[0].status == "ignored"


@pytest.mark.parametrize("event", ["ping", "check_run", "issue_comment"])
def test_unhandled_events_are_recorded_as_ignored(
    client: TestClient, factory: sessionmaker[Session], event: str
) -> None:
    response = post(client, {"zen": "Keep it logically awesome."}, event=event, delivery="d-x")

    assert response.json() == {"status": "ignored"}
    assert stored(factory)[0].event == event


def test_recording_never_logs_the_payload(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    post(client, pr_payload(), delivery="d-log")

    output = capsys.readouterr().out
    assert '"event": "webhook_recorded"' in output
    assert "PAYLOAD-CONTENT-MARKER" not in output


def test_two_identical_deliveries_at_the_same_moment_store_one_row(
    factory: sessionmaker[Session],
) -> None:
    delivery = Delivery(delivery_id="d-race", event="pull_request", payload=pr_payload())
    start = threading.Barrier(2)
    outcomes: list[IntakeOutcome] = []

    def worker() -> None:
        start.wait()  # release both threads together to maximise the overlap
        outcomes.append(record_delivery(factory, delivery, bot_login=TEST_BOT_LOGIN))

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(outcomes) == [IntakeOutcome.ACCEPTED, IntakeOutcome.DUPLICATE]
    assert len(stored(factory)) == 1
