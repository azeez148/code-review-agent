"""Integration tests: the outbox relay, against real PostgreSQL and real RabbitMQ."""

import threading
from typing import Any

import dramatiq
import pytest
from sqlalchemy import Engine, func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from testcontainers.community.rabbitmq import RabbitMqContainer

from review_agent.db.engine import create_session_factory, transaction
from review_agent.runs.broker import EXECUTE_RUN_ACTOR, REVIEW_QUEUE, create_broker, to_message
from review_agent.runs.models import OutboxMessage
from review_agent.runs.relay import RelayResult, relay_one, run_relay
from review_agent.settings import Settings

pytestmark = pytest.mark.integration


@pytest.fixture
def factory(migrated_engine: Engine) -> sessionmaker[Session]:
    return create_session_factory(migrated_engine)


def broker_settings(rabbitmq_url: str) -> Settings:
    return Settings(_env_file=None, database_url="postgresql://u:p@h/db", rabbitmq_url=rabbitmq_url)


def add(factory: sessionmaker[Session], *run_ids: int, topic: str = "review_run") -> None:
    for run_id in run_ids:
        with transaction(factory) as session:
            session.add(OutboxMessage(topic=topic, payload={"run_id": run_id}))


def rows(factory: sessionmaker[Session]) -> list[OutboxMessage]:
    with transaction(factory) as session:
        return list(session.scalars(select(OutboxMessage).order_by(OutboxMessage.id)))


class Recorder:
    """A fake broker: records run IDs, and raises the queued errors first."""

    def __init__(self, *errors: BaseException) -> None:
        """Fail the first calls with ``errors``, in order."""
        self.errors = list(errors)
        self.sent: list[int] = []

    def __call__(self, _topic: str, payload: dict[str, Any]) -> None:
        if self.errors:
            raise self.errors.pop(0)
        self.sent.append(payload["run_id"])


def test_messages_are_published_in_order_and_only_once(factory: sessionmaker[Session]) -> None:
    add(factory, 1, 2)
    publish = Recorder()

    results = [relay_one(factory, publish) for _ in range(3)]

    assert results == [RelayResult.PUBLISHED, RelayResult.PUBLISHED, RelayResult.IDLE]
    assert publish.sent == [1, 2]
    assert all(row.published_at is not None for row in rows(factory))


def test_a_failed_message_waits_without_blocking_others(factory: sessionmaker[Session]) -> None:
    add(factory, 1, 2)
    publish = Recorder(ConnectionError())

    assert relay_one(factory, publish) is RelayResult.FAILED
    assert relay_one(factory, publish) is RelayResult.PUBLISHED
    assert relay_one(factory, publish) is RelayResult.IDLE  # message 1 is not due yet

    first = rows(factory)[0]
    assert (first.published_at, first.attempts, first.last_error) == (None, 1, "ConnectionError")
    with transaction(factory) as session:
        session.execute(update(OutboxMessage).values(available_at=func.now()))
    assert relay_one(factory, publish) is RelayResult.PUBLISHED
    assert publish.sent == [2, 1]


def test_crash_between_publish_and_commit_sends_the_message_again(
    factory: sessionmaker[Session],
) -> None:
    add(factory, 1)
    publish = Recorder()

    def publish_then_die(topic: str, payload: dict[str, Any]) -> None:
        publish(topic, payload)
        raise KeyboardInterrupt  # not an Exception: like a process dying here

    with pytest.raises(KeyboardInterrupt):
        relay_one(factory, publish_then_die)
    relay_one(factory, publish)

    assert publish.sent == [1, 1]  # a duplicate, never a loss


def test_a_second_relay_skips_the_message_being_published(factory: sessionmaker[Session]) -> None:
    add(factory, 1, 2)
    publishing, release = threading.Event(), threading.Event()
    slow, fast = Recorder(), Recorder()

    def slow_publish(topic: str, payload: dict[str, Any]) -> None:
        publishing.set()
        release.wait(timeout=10)
        slow(topic, payload)

    thread = threading.Thread(target=relay_one, args=(factory, slow_publish))
    thread.start()
    assert publishing.wait(timeout=10)

    results = [relay_one(factory, fast), relay_one(factory, fast)]
    release.set()
    thread.join()

    assert results == [RelayResult.PUBLISHED, RelayResult.IDLE]
    assert (slow.sent, fast.sent) == ([1], [2])


def test_relay_loop_survives_a_database_error_and_stops_on_request(
    factory: sessionmaker[Session],
) -> None:
    add(factory, 1)
    stop = threading.Event()
    publish = Recorder()
    calls = 0

    def flaky_factory_begin() -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OperationalError("connect", None, Exception())
        if publish.sent:
            stop.set()
        return factory.begin()

    class FlakyFactory:
        begin = staticmethod(flaky_factory_begin)

    run_relay(FlakyFactory(), publish, stop, poll_interval_s=0.01)  # type: ignore[arg-type]

    assert publish.sent == [1]


def test_message_reaches_a_real_quorum_queue(
    factory: sessionmaker[Session], rabbitmq: RabbitMqContainer, rabbitmq_url: str
) -> None:
    broker = create_broker(broker_settings(rabbitmq_url), middleware=[])
    add(factory, 42)

    result = relay_one(factory, lambda topic, body: broker.enqueue(to_message(topic, body)))

    assert result is RelayResult.PUBLISHED
    _method, _properties, body = broker.channel.basic_get(REVIEW_QUEUE, auto_ack=True)
    message = dramatiq.Message.decode(body)
    assert (message.actor_name, tuple(message.args)) == (EXECUTE_RUN_ACTOR, (42,))
    output = rabbitmq.exec(["rabbitmqctl", "list_queues", "name", "type", "--quiet"]).output
    assert [REVIEW_QUEUE, "quorum"] in [line.split() for line in output.decode().splitlines()]
    broker.close()


def test_unreachable_broker_keeps_the_message(factory: sessionmaker[Session]) -> None:
    broker = create_broker(broker_settings("amqp://guest:guest@127.0.0.1:1/%2F"), middleware=[])
    add(factory, 1)

    result = relay_one(factory, lambda topic, body: broker.enqueue(to_message(topic, body)))

    assert result is RelayResult.FAILED
    assert rows(factory)[0].last_error == "ConnectionClosed"
