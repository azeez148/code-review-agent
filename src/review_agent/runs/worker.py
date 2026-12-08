"""Dramatiq worker: receive review-run messages and execute the runs.

Responsibility:
    Connect the message queue to ``runs.pipeline``, with bounded retries.

Owns:
    The ``execute_review_run`` actor, its retry and time limits, and worker start-up.

Does not own:
    What executing a run means (``runs.pipeline``) or publishing (``runs.relay``).

Boundaries:
    Nothing happens at import time. Start with
    ``dramatiq review_agent.runs.worker:setup_worker``. Stage errors are retried, then
    dead-lettered; duplicates and lost leases are normal and simply acknowledged.
"""

import os
import socket
import uuid
from collections.abc import Sequence
from typing import Final

import dramatiq
from sqlalchemy.orm import Session, sessionmaker

from review_agent.db.engine import create_db_engine, create_session_factory
from review_agent.log import bind_request_id, clear_request_context, configure_logging, get_logger
from review_agent.runs.broker import EXECUTE_RUN_ACTOR, REVIEW_QUEUE, create_broker
from review_agent.runs.pipeline import MAX_ATTEMPTS, STAGES, Stage, execute_run
from review_agent.settings import get_settings

TIME_LIMIT_MS: Final = 15 * 60 * 1000  # must stay below RabbitMQ's acknowledgement timeout
MIN_BACKOFF_MS: Final = 15_000
MAX_BACKOFF_MS: Final = 5 * 60 * 1000

_log = get_logger(__name__)


def declare_actor(
    broker: dramatiq.Broker,
    session_factory: sessionmaker[Session],
    *,
    stages: Sequence[Stage] = STAGES,
    min_backoff_ms: int = MIN_BACKOFF_MS,
) -> dramatiq.Actor[[int], None]:
    """Register the actor that executes review runs."""

    def execute_review_run(run_id: int) -> None:
        # The audit trail and logs of everything this execution does share this ID.
        bind_request_id(f"run-{run_id}")
        owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex}"
        try:
            result = execute_run(session_factory, run_id, owner, stages=stages)
            _log.info("review_run_executed", run_id=run_id, result=result.value)
        finally:
            clear_request_context()

    return dramatiq.actor(
        actor_name=EXECUTE_RUN_ACTOR,
        queue_name=REVIEW_QUEUE,
        broker=broker,
        max_retries=MAX_ATTEMPTS - 1,
        min_backoff=min_backoff_ms,
        max_backoff=MAX_BACKOFF_MS,
        time_limit=TIME_LIMIT_MS,
    )(execute_review_run)


def setup_worker() -> None:
    """Configure this worker process; the Dramatiq CLI calls it once per process."""
    settings = get_settings()
    configure_logging(settings)
    broker = create_broker(settings)
    engine = create_db_engine(settings, application_name="review-agent-worker")
    declare_actor(broker, create_session_factory(engine))
    dramatiq.set_broker(broker)
    _log.info("worker_started")
