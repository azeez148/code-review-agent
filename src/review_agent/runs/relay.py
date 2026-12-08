"""Outbox relay: move committed outbox messages to RabbitMQ.

Responsibility:
    Publish every unpublished outbox row at least once, and mark it published only
    after RabbitMQ confirmed it.

Owns:
    Claiming rows, retry delays, and the ``python -m review_agent.runs.relay`` process.

Does not own:
    Writing outbox rows (``runs.service``), broker details (``runs.broker``), or what
    the recovery sweep does (``runs.sweep``); this process only runs it periodically.

Boundaries:
    One message per transaction, with its row locked while publishing: concurrent
    relays skip it, and a crash can duplicate at most that message. Consumers must
    therefore be idempotent. Messages are retried for as long as it takes.
"""

import signal
import threading
import time
from collections.abc import Callable
from datetime import timedelta
from enum import StrEnum
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from review_agent.db.engine import create_db_engine, create_session_factory, transaction
from review_agent.log import configure_logging, get_logger
from review_agent.runs.broker import create_broker, to_message
from review_agent.runs.models import OutboxMessage
from review_agent.runs.sweep import SWEEP_INTERVAL_S, sweep_once
from review_agent.settings import get_settings

POLL_INTERVAL_S: Final = 1.0
MAX_RETRY_DELAY_S: Final = 30

Publish = Callable[[str, dict[str, Any]], object]

_log = get_logger(__name__)


class RelayResult(StrEnum):
    """What one relay step did."""

    IDLE = "idle"
    PUBLISHED = "published"
    FAILED = "failed"


def relay_one(session_factory: sessionmaker[Session], publish: Publish) -> RelayResult:
    """Publish the oldest due message, if any; on failure, schedule a retry."""
    with transaction(session_factory) as session:
        message = session.scalars(
            select(OutboxMessage)
            .where(OutboxMessage.published_at.is_(None), OutboxMessage.available_at <= func.now())
            .order_by(OutboxMessage.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        ).one_or_none()
        if message is None:
            return RelayResult.IDLE

        message.attempts += 1
        try:
            publish(message.topic, message.payload)
        except Exception as exc:  # deliberately broad: any failure means "retry later"
            delay = min(2**message.attempts, MAX_RETRY_DELAY_S)
            message.last_error = type(exc).__name__
            message.available_at = func.now() + timedelta(seconds=delay)
            _log.warning(
                "outbox_publish_failed",
                outbox_id=message.id,
                attempts=message.attempts,
                error_type=type(exc).__name__,
                retry_in_s=delay,
            )
            return RelayResult.FAILED

        message.published_at = func.now()
        message.last_error = None
        _log.info("outbox_published", outbox_id=message.id, topic=message.topic)
        return RelayResult.PUBLISHED


def run_relay(
    session_factory: sessionmaker[Session],
    publish: Publish,
    stop: threading.Event,
    poll_interval_s: float = POLL_INTERVAL_S,
) -> None:
    """Relay messages and sweep for abandoned runs until ``stop`` is set.

    Survives database outages: both jobs simply try again.
    """
    next_sweep = time.monotonic()
    while not stop.is_set():
        try:
            if time.monotonic() >= next_sweep:
                next_sweep = time.monotonic() + SWEEP_INTERVAL_S
                sweep_once(session_factory)
            result = relay_one(session_factory, publish)
        except SQLAlchemyError as exc:
            _log.warning("relay_database_error", error_type=type(exc).__name__)
            result = RelayResult.FAILED
        if result is not RelayResult.PUBLISHED:
            stop.wait(poll_interval_s)


def main() -> None:
    """Run the relay process until SIGTERM or Ctrl+C."""
    settings = get_settings()
    configure_logging(settings)
    broker = create_broker(settings, middleware=[])
    engine = create_db_engine(settings, application_name="review-agent-relay")
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())

    _log.info("relay_started")
    try:
        run_relay(
            create_session_factory(engine),
            lambda topic, payload: broker.enqueue(to_message(topic, payload)),
            stop,
        )
    finally:
        broker.close()
        engine.dispose()
        _log.info("relay_stopped")


if __name__ == "__main__":
    main()
