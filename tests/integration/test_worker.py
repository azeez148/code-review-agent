"""Integration tests: run execution, crash recovery, fencing and retries."""

import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import dramatiq
import pytest
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session, sessionmaker
from testcontainers.community.rabbitmq import RabbitMqContainer

from review_agent.audit.models import AuditEvent
from review_agent.db.engine import create_session_factory, transaction
from review_agent.github.models import Installation, PullRequest, Repository
from review_agent.runs.broker import (
    REVIEW_QUEUE,
    QuorumRabbitmqBroker,
    create_broker,
    to_message,
)
from review_agent.runs.models import OutboxMessage, ReviewRun, ReviewStage
from review_agent.runs.pipeline import (
    LEASE_S,
    MAX_ATTEMPTS,
    STAGES,
    ExecutionResult,
    Stage,
    StageFailedError,
    execute_run,
)
from review_agent.runs.relay import relay_one
from review_agent.runs.service import sync_runs
from review_agent.runs.worker import TIME_LIMIT_MS, declare_actor
from review_agent.settings import Settings

pytestmark = pytest.mark.integration

PAST = datetime(2020, 1, 1, tzinfo=UTC)


@pytest.fixture
def factory(migrated_engine: Engine) -> sessionmaker[Session]:
    return create_session_factory(migrated_engine)


@pytest.fixture
def run_id(factory: sessionmaker[Session]) -> int:
    """A queued run with its outbox message, created the way production does."""
    installation = Installation(
        github_installation_id=77, github_account_id=2, account_login="a", account_type="User"
    )
    repository = Repository(
        installation=installation, github_repo_id=3, full_name="a/w", is_private=True
    )
    pr = PullRequest(
        repository=repository,
        number=1,
        github_pr_id=4,
        author_login="octocat",
        author_type="User",
        state="open",
        is_draft=False,
        is_fork=False,
        merged=False,
        base_ref="main",
        base_sha="a" * 40,
        head_ref="f",
        head_sha="b" * 40,
        github_updated_at=datetime.now(UTC),
    )
    with transaction(factory) as session:
        session.add(pr)
        session.flush()
        run = sync_runs(session, pr.id, github_installation_id=77)
        assert run is not None
        return run.id


def get_run(factory: sessionmaker[Session]) -> ReviewRun:
    with transaction(factory) as session:
        return session.scalars(select(ReviewRun)).one()


def set_run(factory: sessionmaker[Session], **values: Any) -> None:
    with transaction(factory) as session:
        session.execute(update(ReviewRun).values(**values))


def stages(factory: sessionmaker[Session]) -> dict[str, tuple[str, int]]:
    with transaction(factory) as session:
        rows = session.scalars(select(ReviewStage).order_by(ReviewStage.position))
        return {row.name: (row.status, row.attempt) for row in rows}


def last_audit(factory: sessionmaker[Session]) -> AuditEvent:
    with transaction(factory) as session:
        return session.scalars(select(AuditEvent).order_by(AuditEvent.id.desc()).limit(1)).one()


class Steps:
    """Stages ``a`` and ``b`` that record calls; ``hook`` runs inside ``b``."""

    def __init__(self, hook: Any = None) -> None:
        """Run ``hook()`` during stage ``b``."""
        self.calls: list[str] = []
        self.hook = hook or (lambda: None)

    @property
    def stages(self) -> list[Stage]:
        return [Stage("a", self._a), Stage("b", self._b)]

    def _a(self, _run_id: int) -> dict[str, Any]:
        self.calls.append("a")
        return {}

    def _b(self, _run_id: int) -> dict[str, Any]:
        self.calls.append("b")
        self.hook()
        return {"ok": True}


def fail() -> None:
    raise ValueError("SECRET CODE IN ERROR")


def crash() -> None:
    raise KeyboardInterrupt  # bypasses all error handling, like a killed worker


def test_a_run_completes_every_stage_once(factory: sessionmaker[Session], run_id: int) -> None:
    assert execute_run(factory, run_id, "w1") is ExecutionResult.COMPLETED

    run = get_run(factory)
    assert (run.status, run.outcome, run.partial) == ("completed", "passed", True)
    assert (run.lease_owner, run.attempt) == (None, 1)
    assert stages(factory) == {stage.name: ("succeeded", 1) for stage in STAGES}
    event = last_audit(factory)
    assert (event.action, event.github_installation_id) == ("review_run_completed", 77)


def test_duplicate_messages_do_nothing(factory: sessionmaker[Session], run_id: int) -> None:
    during: list[ExecutionResult] = []
    other = Steps()
    steps = Steps(lambda: during.append(execute_run(factory, run_id, "w2", stages=other.stages)))

    execute_run(factory, run_id, "w1", stages=steps.stages)
    after = execute_run(factory, run_id, "w3", stages=other.stages)

    assert [*during, after] == [ExecutionResult.NOT_CLAIMED] * 2
    assert other.calls == []


def test_a_crashed_run_resumes_after_its_last_checkpoint(
    factory: sessionmaker[Session], run_id: int
) -> None:
    with pytest.raises(KeyboardInterrupt):
        execute_run(factory, run_id, "w1", stages=Steps(crash).stages)
    resumed = Steps()
    assert execute_run(factory, run_id, "w2", stages=resumed.stages) is ExecutionResult.NOT_CLAIMED

    set_run(factory, lease_expires_at=PAST)
    result = execute_run(factory, run_id, "w2", stages=resumed.stages)

    assert result is ExecutionResult.COMPLETED
    assert resumed.calls == ["b"]  # stage a was not repeated
    assert stages(factory) == {"a": ("succeeded", 1), "b": ("succeeded", 2)}


@pytest.mark.parametrize(
    "change",
    [
        {"lease_owner": "someone-else"},
        {
            "status": "superseded",
            "finished_at": PAST,
            "lease_owner": None,
            "lease_expires_at": None,
        },
    ],
    ids=["taken-over", "superseded"],
)
@pytest.mark.parametrize("ending", ["succeeds", "fails"])
def test_a_worker_that_lost_its_run_cannot_write(
    factory: sessionmaker[Session], run_id: int, change: dict[str, Any], ending: str
) -> None:
    def lose_lease() -> None:
        set_run(factory, **change)
        if ending == "fails":
            fail()

    result = execute_run(factory, run_id, "w1", stages=Steps(lose_lease).stages)

    assert result is ExecutionResult.LEASE_LOST
    assert stages(factory)["b"] == ("running", 1)  # neither success nor failure recorded
    assert get_run(factory).status == change.get("status", "running")


def test_a_failed_stage_is_retried_without_leaking_its_error(
    factory: sessionmaker[Session], run_id: int
) -> None:
    with pytest.raises(StageFailedError) as excinfo:
        execute_run(factory, run_id, "w1", stages=Steps(fail).stages)
    assert str(excinfo.value) == "stage b failed: ValueError"
    assert excinfo.value.__context__ is None
    assert (get_run(factory).status, get_run(factory).lease_owner) == ("running", None)

    retry = Steps()
    assert execute_run(factory, run_id, "w2", stages=retry.stages) is ExecutionResult.COMPLETED
    assert retry.calls == ["b"]


def test_the_last_failed_attempt_fails_the_run(factory: sessionmaker[Session], run_id: int) -> None:
    for _ in range(MAX_ATTEMPTS):
        with pytest.raises(StageFailedError):
            execute_run(factory, run_id, "w", stages=Steps(fail).stages)

    assert get_run(factory).status == "failed"
    event = last_audit(factory)
    assert (event.action, event.outcome) == ("review_run_failed", "failure")
    assert event.details == {"reason": "stage_failed", "stage": "b", "error_type": "ValueError"}


def test_a_run_that_keeps_crashing_workers_is_given_up(
    factory: sessionmaker[Session], run_id: int
) -> None:
    for _ in range(MAX_ATTEMPTS):
        with pytest.raises(KeyboardInterrupt):
            execute_run(factory, run_id, "w", stages=Steps(crash).stages)
        set_run(factory, lease_expires_at=PAST)

    steps = Steps()
    assert execute_run(factory, run_id, "w", stages=steps.stages) is ExecutionResult.FAILED
    assert steps.calls == []
    assert get_run(factory).status == "failed"


def test_heartbeat_keeps_a_long_stage_owned(factory: sessionmaker[Session], run_id: int) -> None:
    attempts: list[ExecutionResult] = []

    def outlive_the_lease() -> None:
        time.sleep(2.5)
        attempts.append(execute_run(factory, run_id, "thief"))

    result = execute_run(factory, run_id, "w1", stages=Steps(outlive_the_lease).stages, lease_s=1.5)

    assert (result, attempts) == (ExecutionResult.COMPLETED, [ExecutionResult.NOT_CLAIMED])


@pytest.fixture
def broker(rabbitmq_url: str) -> Iterator[QuorumRabbitmqBroker]:
    broker = create_broker(
        Settings(_env_file=None, database_url="postgresql://u:p@h/db", rabbitmq_url=rabbitmq_url)
    )
    broker.declare_queue(REVIEW_QUEUE, ensure=True)
    broker.channel.queue_purge(REVIEW_QUEUE)
    yield broker
    broker.close()


def wait_for_status(factory: sessionmaker[Session], status: str) -> None:
    deadline = datetime.now(UTC) + timedelta(seconds=30)
    while get_run(factory).status != status:
        assert datetime.now(UTC) < deadline, f"run is still {get_run(factory).status}"
        time.sleep(0.1)


def relay(factory: sessionmaker[Session], broker: QuorumRabbitmqBroker) -> None:
    relay_one(factory, lambda topic, payload: broker.enqueue(to_message(topic, payload)))


@pytest.mark.usefixtures("run_id")
def test_outbox_to_completed_run_through_rabbitmq(
    factory: sessionmaker[Session], broker: QuorumRabbitmqBroker
) -> None:
    declare_actor(broker, factory)
    worker = dramatiq.Worker(broker, worker_threads=1, worker_timeout=100)
    worker.start()
    try:
        relay(factory, broker)
        wait_for_status(factory, "completed")
    finally:
        worker.stop()

    with transaction(factory) as session:
        assert session.scalars(select(OutboxMessage)).one().published_at is not None
    assert last_audit(factory).correlation_id == f"run-{get_run(factory).id}"


@pytest.mark.usefixtures("run_id")
def test_exhausted_retries_reach_the_dead_letter_queue_without_the_error_text(
    factory: sessionmaker[Session], broker: QuorumRabbitmqBroker
) -> None:
    declare_actor(broker, factory, stages=Steps(fail).stages, min_backoff_ms=50)
    worker = dramatiq.Worker(broker, worker_threads=1, worker_timeout=100)
    worker.start()
    body = None
    try:
        relay(factory, broker)
        wait_for_status(factory, "failed")
        for _ in range(100):
            _method, _properties, body = broker.channel.basic_get(f"{REVIEW_QUEUE}.XQ", True)
            if body is not None:
                break
            time.sleep(0.1)
    finally:
        worker.stop()

    assert body is not None
    # The dead-lettered copy is the one last sent, so it counts retries, not attempts.
    assert json.loads(body)["options"]["retries"] == MAX_ATTEMPTS - 1
    assert b"StageFailedError" in body
    assert b"SECRET CODE" not in body


def test_job_time_limit_fits_inside_rabbitmqs_acknowledgement_timeout(
    rabbitmq: RabbitMqContainer,
) -> None:
    command = ["rabbitmqctl", "eval", "application:get_env(rabbit, consumer_timeout)."]
    output = rabbitmq.exec(command).output.decode()

    timeout_ms = int(output.strip().removeprefix("{ok,").removesuffix("}"))
    assert timeout_ms > TIME_LIMIT_MS + LEASE_S * 1000
