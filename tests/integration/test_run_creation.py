"""Integration tests: PR events create, keep, supersede and cancel review runs."""

import itertools
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session, sessionmaker

from review_agent.audit.models import AuditEvent
from review_agent.db.engine import create_session_factory, transaction
from review_agent.github.models import PullRequest
from review_agent.runs import service
from review_agent.runs.models import OutboxMessage, ReviewRun
from review_agent.webhooks.handlers import ProcessingResult, process_delivery
from review_agent.webhooks.intake import Delivery, record_delivery
from tests.payloads import FORK_REPO, INSTALLATION_ID, installation_event, pull_request_event

pytestmark = pytest.mark.integration

A, B = "a1" * 20, "b2" * 20
ALLOWED = frozenset({"acme/widgets"})
_ids = itertools.count(1)

Deliver = Callable[..., ProcessingResult]


@pytest.fixture
def factory(migrated_engine: Engine) -> sessionmaker[Session]:
    return create_session_factory(migrated_engine)


@pytest.fixture
def deliver(factory: sessionmaker[Session]) -> Deliver:
    """Deliver a PR event at a given minute, after making the installation known."""

    def send(
        event: str, payload: dict[str, Any], allowed: frozenset[str] = ALLOWED
    ) -> ProcessingResult:
        delivery = Delivery(delivery_id=f"run-{next(_ids)}", event=event, payload=payload)
        record_delivery(factory, delivery, bot_login=None)
        return process_delivery(factory, delivery, review_repositories=allowed)

    send("installation", installation_event())

    def pr(minute: int, *, allowed: frozenset[str] = ALLOWED, **fields: Any) -> ProcessingResult:
        fields.setdefault("head_sha", A)
        stamp = f"2026-12-08T10:{minute:02d}:00Z"
        return send("pull_request", pull_request_event(updated_at=stamp, **fields), allowed)

    return pr


def runs(factory: sessionmaker[Session]) -> list[ReviewRun]:
    with transaction(factory) as session:
        return list(session.scalars(select(ReviewRun).order_by(ReviewRun.id)))


def statuses(factory: sessionmaker[Session]) -> list[tuple[str, str]]:
    return [(run.head_sha, run.status) for run in runs(factory)]


def outbox(factory: sessionmaker[Session]) -> list[dict[str, Any]]:
    with transaction(factory) as session:
        return list(session.scalars(select(OutboxMessage.payload).order_by(OutboxMessage.id)))


def audit(factory: sessionmaker[Session]) -> list[tuple[str, str | None]]:
    with transaction(factory) as session:
        events = session.scalars(select(AuditEvent).order_by(AuditEvent.id))
        return [(event.action, (event.details or {}).get("reason")) for event in events]


def set_run(factory: sessionmaker[Session], run_id: int, **values: Any) -> None:
    """Put a run into a state a worker would have produced."""
    with transaction(factory) as session:
        session.execute(update(ReviewRun).where(ReviewRun.id == run_id).values(**values))


def finish(factory: sessionmaker[Session], run_id: int, status: str) -> None:
    outcome = "passed" if status == "completed" else None
    set_run(factory, run_id, status=status, outcome=outcome, finished_at=datetime.now(UTC))


def test_opened_pr_creates_one_run_with_its_message_and_audit_event(
    factory: sessionmaker[Session], deliver: Deliver
) -> None:
    deliver(0)

    [run] = runs(factory)
    assert (run.head_sha, run.status, run.trigger) == (A, "queued", "pull_request")
    assert outbox(factory) == [{"run_id": run.id}]
    with transaction(factory) as session:
        event = session.scalars(select(AuditEvent)).one()
        assert (event.action, event.resource_id) == ("review_run_created", str(run.id))
        assert event.github_installation_id == INSTALLATION_ID
        assert event.delivery_id is not None


def test_replayed_and_unrelated_events_create_nothing(
    factory: sessionmaker[Session], deliver: Deliver
) -> None:
    deliver(0)
    deliver(0)  # the same snapshot under a new delivery ID
    deliver(1, action="labeled")

    assert statuses(factory) == [(A, "queued")]
    assert len(outbox(factory)) == 1


def test_new_push_supersedes_the_running_run_and_releases_its_lease(
    factory: sessionmaker[Session], deliver: Deliver
) -> None:
    deliver(0)
    set_run(
        factory,
        runs(factory)[0].id,
        status="running",
        lease_owner="worker-1",
        lease_expires_at=datetime.now(UTC),
    )

    deliver(1, action="synchronize", head_sha=B)

    old, new = runs(factory)
    assert (old.status, old.superseded_by_id, old.lease_owner) == ("superseded", new.id, None)
    assert old.finished_at is not None
    assert (new.head_sha, new.status) == (B, "queued")


def test_late_older_event_changes_no_runs(factory: sessionmaker[Session], deliver: Deliver) -> None:
    deliver(5, action="synchronize", head_sha=B)

    deliver(0, head_sha=A)

    assert statuses(factory) == [(B, "queued")]


def test_closing_cancels_and_reopening_the_same_commit_runs_again(
    factory: sessionmaker[Session], deliver: Deliver
) -> None:
    deliver(0)
    deliver(1, action="closed", state="closed")
    assert statuses(factory) == [(A, "cancelled")]

    deliver(2, action="reopened")

    assert statuses(factory) == [(A, "cancelled"), (A, "queued")]
    assert ("review_run_cancelled", "pull_request_closed") in audit(factory)


@pytest.mark.parametrize("status", ["completed", "failed"])
def test_an_answered_commit_is_not_reviewed_again(
    factory: sessionmaker[Session], deliver: Deliver, status: str
) -> None:
    deliver(0)
    finish(factory, runs(factory)[0].id, status)

    deliver(1, action="labeled")

    assert statuses(factory) == [(A, status)]


def test_force_push_back_to_a_reviewed_commit_stops_the_newer_run(
    factory: sessionmaker[Session], deliver: Deliver
) -> None:
    deliver(0)
    reviewed = runs(factory)[0]
    finish(factory, reviewed.id, "completed")
    deliver(1, action="synchronize", head_sha=B)

    deliver(2, action="synchronize", head_sha=A)

    assert statuses(factory) == [(A, "completed"), (B, "superseded")]
    assert runs(factory)[1].superseded_by_id == reviewed.id


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"allowed": frozenset()}, "repository_not_enabled"),
        ({"allowed": frozenset({"acme/other"})}, "repository_not_enabled"),
        ({"draft": True}, "draft"),
        ({"head_repo": FORK_REPO}, "fork"),
        ({"author": {"id": 9, "login": "dependabot[bot]", "type": "Bot"}}, "bot_author"),
    ],
)
def test_skipped_prs_get_no_run_and_one_recorded_reason(
    factory: sessionmaker[Session], deliver: Deliver, fields: dict[str, Any], reason: str
) -> None:
    deliver(0, **fields)
    deliver(1, action="labeled", **fields)

    assert runs(factory) == []
    assert outbox(factory) == []
    assert audit(factory) == [("review_run_skipped", reason)]


def test_draft_gets_its_run_when_ready_and_loses_it_when_drafted_again(
    factory: sessionmaker[Session], deliver: Deliver
) -> None:
    deliver(0, draft=True)
    deliver(1, action="ready_for_review")
    assert statuses(factory) == [(A, "queued")]

    deliver(2, action="converted_to_draft", draft=True)

    assert statuses(factory) == [(A, "cancelled")]


def test_failed_run_creation_rolls_back_the_pr_update_too(
    factory: sessionmaker[Session], deliver: Deliver, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError

    monkeypatch.setattr(service, "record_audit", broken)

    assert deliver(0) == ProcessingResult("failed", "RuntimeError")

    assert runs(factory) == []
    assert outbox(factory) == []
    with transaction(factory) as session:
        assert session.scalars(select(PullRequest)).all() == []


def test_simultaneous_events_for_one_pr_create_one_run(
    factory: sessionmaker[Session], deliver: Deliver
) -> None:
    start = threading.Barrier(4)
    results: list[ProcessingResult] = []

    def worker() -> None:
        start.wait()
        results.append(deliver(0))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert results == [ProcessingResult("processed")] * 4
    assert statuses(factory) == [(A, "queued")]
    assert len(outbox(factory)) == 1


def test_removing_a_repository_from_the_allowlist_cancels_its_active_run(
    factory: sessionmaker[Session], deliver: Deliver
) -> None:
    deliver(0)

    deliver(1, action="labeled", allowed=frozenset())

    assert statuses(factory) == [(A, "cancelled")]
