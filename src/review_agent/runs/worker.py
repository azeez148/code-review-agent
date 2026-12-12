"""Dramatiq worker: execute review runs and close leftover checks.

Responsibility:
    Connect the message queue to ``runs.pipeline``, with bounded retries.

Owns:
    The ``execute_review_run`` and ``close_check`` actors, their limits, and start-up,
    including which parts make up a review.

Does not own:
    What executing a run means (``runs.pipeline``) or sending outbox
    messages (``runs.relay``).

Boundaries:
    Nothing happens at import time. Start with
    ``dramatiq review_agent.runs.worker:setup_worker``. Stage errors are retried, then
    dead-lettered; duplicates and lost leases are normal and simply acknowledged.
"""

import os
import socket
import uuid
from collections.abc import Callable, Sequence
from functools import partial
from typing import Any, Final

import dramatiq
from sqlalchemy.orm import Session, sessionmaker

from review_agent.db.engine import create_db_engine, create_session_factory
from review_agent.github.client import GitHubAppClient
from review_agent.log import bind_request_id, clear_request_context, configure_logging, get_logger
from review_agent.runs.broker import (
    CLOSE_CHECK_ACTOR,
    EXECUTE_RUN_ACTOR,
    REVIEW_QUEUE,
    create_broker,
)
from review_agent.runs.pipeline import MAX_ATTEMPTS, Stage, create_stages, execute_run
from review_agent.runs.preparation import Preparation
from review_agent.runs.publisher import CheckPublisher
from review_agent.runs.report import describe
from review_agent.runs.target import RunTargets
from review_agent.settings import Settings, get_settings

TIME_LIMIT_MS: Final = 15 * 60 * 1000  # must stay below RabbitMQ's acknowledgement timeout
MIN_BACKOFF_MS: Final = 15_000
MAX_BACKOFF_MS: Final = 5 * 60 * 1000
CLOSE_TIME_LIMIT_MS: Final = 5 * 60 * 1000
CLOSE_MAX_RETRIES: Final = 25  # over an hour on average: outlasts GitHub's hourly limit

_log = get_logger(__name__)


class CheckCloseError(Exception):
    """Closing a check failed. Names the error type only, like ``StageFailedError``."""


def declare_actor(
    broker: dramatiq.Broker,
    session_factory: sessionmaker[Session],
    *,
    new_stages: Callable[[], Sequence[Stage]] = create_stages,
    min_backoff_ms: int = MIN_BACKOFF_MS,
) -> dramatiq.Actor[[int], None]:
    """Register the actor that executes review runs.

    ``new_stages`` is called for every execution, so that stages can share data in
    memory without two runs ever seeing each other's code.
    """

    def execute_review_run(run_id: int) -> None:
        # The audit trail and logs of everything this execution does share this ID.
        bind_request_id(f"run-{run_id}")
        owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex}"
        try:
            result = execute_run(session_factory, run_id, owner, stages=new_stages())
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


def declare_close_actor(
    broker: dramatiq.Broker,
    close_check: Callable[[int], bool],
    *,
    min_backoff_ms: int = MIN_BACKOFF_MS,
) -> dramatiq.Actor[[int], None]:
    """Register the actor that closes the checks of runs that ended without a result."""

    def close(run_id: int) -> None:
        bind_request_id(f"run-{run_id}")
        error_type: str | None = None
        try:
            closed = close_check(run_id)
            _log.info("check_close_handled", run_id=run_id, closed=closed)
        except Exception as exc:  # reported below, outside this block, so nothing is chained
            error_type = type(exc).__name__
        finally:
            clear_request_context()
        if error_type is not None:
            msg = f"closing the check of run {run_id} failed: {error_type}"
            raise CheckCloseError(msg)

    return dramatiq.actor(
        actor_name=CLOSE_CHECK_ACTOR,
        queue_name=REVIEW_QUEUE,
        broker=broker,
        max_retries=CLOSE_MAX_RETRIES,
        min_backoff=min_backoff_ms,
        max_backoff=MAX_BACKOFF_MS,
        time_limit=CLOSE_TIME_LIMIT_MS,
    )(close)


def create_github_client(settings: Settings) -> GitHubAppClient | None:
    """Return the GitHub client, or ``None`` if there is no GitHub App.

    Only development and test can lack one: ``Settings`` requires it elsewhere.
    """
    if not settings.github_app_configured:
        _log.warning("github_app_not_configured", effect="runs review nothing and show no check")
        return None
    return GitHubAppClient.from_settings(settings)


def create_review_stages(
    targets: RunTargets, github: GitHubAppClient, publisher: CheckPublisher
) -> tuple[Stage, ...]:
    """Return the stages for one execution, sharing one new workspace."""
    preparation = Preparation(targets, github)

    def publish(run_id: int) -> dict[str, Any]:
        return publisher.publish_result(run_id, describe(preparation.result(run_id)))

    return create_stages(
        {
            "open_check": publisher.open_check,
            "resolve_config": preparation.resolve_config,
            "compute_scope": preparation.compute_scope,
            "build_context": preparation.build_context,
            "publish": publish,
        }
    )


def setup_worker() -> None:
    """Configure this worker process; the Dramatiq CLI calls it once per process."""
    settings = get_settings()
    configure_logging(settings)
    broker = create_broker(settings)
    engine = create_db_engine(settings, application_name="review-agent-worker")
    session_factory = create_session_factory(engine)
    github = create_github_client(settings)
    if github is None:
        declare_actor(broker, session_factory)
        declare_close_actor(broker, lambda _run_id: False)  # there are no checks
    else:
        targets = RunTargets(session_factory, settings.review_repositories)
        publisher = CheckPublisher(session_factory, github, targets)
        new_stages = partial(create_review_stages, targets, github, publisher)
        declare_actor(broker, session_factory, new_stages=new_stages)
        declare_close_actor(broker, publisher.close_check)
    dramatiq.set_broker(broker)
    _log.info("worker_started")
