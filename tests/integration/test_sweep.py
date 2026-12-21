"""Integration tests: the recovery sweep re-queues abandoned runs and nothing else."""

import threading
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, func, select, text, update
from sqlalchemy.orm import Session, sessionmaker

from review_agent.audit.models import AuditEvent
from review_agent.db.engine import create_session_factory, transaction
from review_agent.runs.models import OutboxMessage, ReviewRun
from review_agent.runs.relay import run_relay
from review_agent.runs.sweep import sweep_once
from tests.conftest import PROJECT_ROOT

pytestmark = pytest.mark.integration


def ago(**kwargs: int) -> datetime:
    return datetime.now(UTC) - timedelta(**kwargs)


@pytest.fixture
def factory(migrated_engine: Engine) -> sessionmaker[Session]:
    """A database with one queued run whose outbox message was already published."""
    seed = (PROJECT_ROOT / "tests" / "smoke" / "pipeline.sql").read_text(encoding="utf-8")
    with migrated_engine.begin() as conn:
        conn.execute(text(seed))
        conn.execute(text("UPDATE outbox_messages SET published_at = now()"))
    return create_session_factory(migrated_engine)


def set_run(factory: sessionmaker[Session], **values: Any) -> None:
    with transaction(factory) as session:
        session.execute(update(ReviewRun).values(**values))


def unsent(factory: sessionmaker[Session]) -> int:
    with transaction(factory) as session:
        rows = session.scalars(select(OutboxMessage).where(OutboxMessage.published_at.is_(None)))
        return len(rows.all())


EXPIRED = {"status": "running", "lease_owner": "dead", "lease_expires_at": ago(seconds=1)}


@pytest.mark.parametrize(
    ("values", "reason"),
    [
        ({**EXPIRED, "updated_at": ago(minutes=2)}, "lease_expired"),
        ({"status": "running", "updated_at": ago(minutes=11)}, "stale"),
        ({"status": "queued", "updated_at": ago(minutes=11)}, "stale"),
    ],
    ids=["crashed-worker", "lost-retry", "lost-message"],
)
def test_abandoned_runs_are_requeued_once(
    factory: sessionmaker[Session], values: dict[str, Any], reason: str
) -> None:
    set_run(factory, **values)

    assert sweep_once(factory) == 1
    assert sweep_once(factory) == 0  # not again while the first message is on its way

    assert unsent(factory) == 1
    with transaction(factory) as session:
        event = session.scalars(select(AuditEvent)).one()
        assert (event.action, event.details) == ("review_run_requeued", {"reason": reason})
        assert event.github_installation_id is not None


@pytest.mark.parametrize(
    "values",
    [
        # The database's clock, read during the test: a slow test run must not age it.
        {"status": "queued", "updated_at": func.now() - timedelta(minutes=5)},
        {
            "status": "running",
            "lease_owner": "alive",
            "lease_expires_at": datetime.now(UTC) + timedelta(hours=1),
            "updated_at": ago(minutes=30),
        },
        {"status": "cancelled", "finished_at": ago(hours=1), "updated_at": ago(hours=1)},
    ],
    ids=["recently-queued", "leased", "finished"],
)
def test_healthy_and_finished_runs_are_left_alone(
    factory: sessionmaker[Session], values: dict[str, Any]
) -> None:
    set_run(factory, **values)

    assert sweep_once(factory) == 0


def test_no_second_message_while_one_is_still_unsent(factory: sessionmaker[Session]) -> None:
    set_run(factory, status="queued", updated_at=ago(hours=1))
    with transaction(factory) as session:
        session.execute(update(OutboxMessage).values(published_at=None))

    assert sweep_once(factory) == 0


def test_the_relay_process_runs_the_sweep(factory: sessionmaker[Session]) -> None:
    set_run(factory, **EXPIRED, updated_at=ago(minutes=2))
    stop = threading.Event()
    sent: list[dict[str, Any]] = []

    def publish(_topic: str, payload: dict[str, Any]) -> None:
        sent.append(payload)
        stop.set()

    timeout = threading.Timer(10, stop.set)
    timeout.start()
    run_relay(factory, publish, stop, poll_interval_s=0.01)
    timeout.cancel()

    assert len(sent) == 1
