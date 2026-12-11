"""RabbitMQ connection and the message contract between the relay and the workers.

Responsibility:
    Build a Dramatiq broker with the delivery guarantees ADR-0005 requires, and turn
    outbox messages into Dramatiq messages.

Owns:
    Queue and actor names, quorum queues, publisher confirms, connection timeouts.

Does not own:
    When to publish (``runs.relay``) or the actor that consumes messages (Task 4).

Boundaries:
    Messages carry identifiers only; workers load current state from the database.
"""

from typing import Any, Final

import dramatiq
from dramatiq.brokers.rabbitmq import RabbitmqBroker

from review_agent.runs.service import CLOSE_CHECK_TOPIC, REVIEW_RUN_TOPIC
from review_agent.settings import Settings

REVIEW_QUEUE: Final = "reviews"
EXECUTE_RUN_ACTOR: Final = "execute_review_run"
CLOSE_CHECK_ACTOR: Final = "close_check"
_ACTORS: Final = {REVIEW_RUN_TOPIC: EXECUTE_RUN_ACTOR, CLOSE_CHECK_TOPIC: CLOSE_CHECK_ACTOR}

# The relay holds a row lock while publishing, so an unreachable or paused broker must
# fail in seconds. "Blocked" is RabbitMQ pausing publishers when low on memory or disk.
CONNECT_TIMEOUT_S: Final = 5
BLOCKED_TIMEOUT_S: Final = 10


class UnknownTopicError(ValueError):
    """An outbox row has a topic nobody consumes."""


class QuorumRabbitmqBroker(RabbitmqBroker):
    """Dramatiq's RabbitMQ broker, declaring its work queues as quorum queues.

    Overrides a private Dramatiq method because there is no public option; an
    integration test checks the resulting queue type on a real server.
    """

    def _build_queue_arguments(self, queue_name: str) -> dict[str, Any]:
        arguments: dict[str, Any] = super()._build_queue_arguments(queue_name)  # type: ignore[no-untyped-call]
        return {**arguments, "x-queue-type": "quorum"}


def create_broker(
    settings: Settings, *, middleware: list[dramatiq.Middleware] | None = None
) -> QuorumRabbitmqBroker:
    """Create the broker; it connects on first use.

    Raises:
        ValueError: if ``RABBITMQ_URL`` is not configured.
    """
    if settings.rabbitmq_url is None:
        msg = "RABBITMQ_URL is required by the relay and worker processes"
        raise ValueError(msg)
    broker = QuorumRabbitmqBroker(
        url=settings.rabbitmq_url.get_secret_value().split(";"),  # one URL per cluster node
        confirm_delivery=True,  # off by default; without it "sent" proves nothing
        middleware=middleware,
    )
    for parameters in broker.parameters:
        parameters.socket_timeout = CONNECT_TIMEOUT_S
        parameters.stack_timeout = CONNECT_TIMEOUT_S
        parameters.blocked_connection_timeout = BLOCKED_TIMEOUT_S
    return broker


def to_message(topic: str, payload: dict[str, Any]) -> dramatiq.Message[Any]:
    """Translate an outbox row into the Dramatiq message its worker expects."""
    if topic not in _ACTORS:
        raise UnknownTopicError(topic)
    return dramatiq.Message(
        queue_name=REVIEW_QUEUE,
        actor_name=_ACTORS[topic],
        args=(payload["run_id"],),
        kwargs={},
        options={},
    )
