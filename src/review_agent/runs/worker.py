"""Dramatiq worker: execute review runs and close leftover checks.

Responsibility:
    Connect the message queue to ``runs.pipeline``, with bounded retries.

Owns:
    The ``execute_review_run`` and ``close_check`` actors, their limits, and start-up,
    including which parts make up a review and which adapter belongs to which AI provider.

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
from pydantic import SecretStr
from sqlalchemy.orm import Session, sessionmaker

from review_agent.db.engine import create_db_engine, create_session_factory
from review_agent.github.client import GitHubAppClient
from review_agent.llm.anthropic import AnthropicClient
from review_agent.llm.client import LLMClient
from review_agent.llm.gemini import GeminiClient
from review_agent.llm.registry import Provider, selectable_model
from review_agent.log import bind_request_id, clear_request_context, configure_logging, get_logger
from review_agent.review.spending import PaidCalls, SpendingLimits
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
from review_agent.runs.review import Reviewer, ReviewSteps
from review_agent.runs.target import RunTargets
from review_agent.settings import Settings, get_settings

TIME_LIMIT_MS: Final = 15 * 60 * 1000  # must stay below RabbitMQ's acknowledgement timeout
MIN_BACKOFF_MS: Final = 15_000
MAX_BACKOFF_MS: Final = 5 * 60 * 1000
CLOSE_TIME_LIMIT_MS: Final = 5 * 60 * 1000
CLOSE_MAX_RETRIES: Final = 25  # over an hour on average: outlasts GitHub's hourly limit

_ADAPTERS: Final[dict[Provider, Callable[[SecretStr], LLMClient]]] = {
    "anthropic": AnthropicClient,
    "gemini": GeminiClient,
}

_log = get_logger(__name__)


class MissingApiKeyError(ValueError):
    """There is a key for an AI provider, but not for the one the model belongs to."""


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


def create_reviewer(settings: Settings, session_factory: sessionmaker[Session]) -> Reviewer | None:
    """Return the AI to review with, or ``None`` without any API key.

    The model decides the provider. A key for another provider stops the worker instead of
    switching reviews off: the owner clearly wanted reviews, and must not have to guess why
    there are none. Nor is another model chosen: that could send code to the wrong company.

    Raises:
        UnknownModelError: if the configured model is not one that reviews may use.
        MissingApiKeyError: if only other providers have a key.
    """
    keys: dict[Provider, SecretStr | None] = {
        "anthropic": settings.ai_review_anthropic_api_key,
        "gemini": settings.ai_review_gemini_api_key,
    }
    if all(key is None for key in keys.values()):
        _log.info("ai_review_not_configured", effect="checks show only what would be reviewed")
        return None
    model = selectable_model(settings.ai_review_model)
    key = keys[model.provider]
    if key is None:
        msg = (
            f"AI_REVIEW_MODEL is {model.name}, which needs "
            f"AI_REVIEW_{model.provider.upper()}_API_KEY, but only another provider has a key"
        )
        raise MissingApiKeyError(msg)
    limits = SpendingLimits(settings.ai_review_run_limit_usd, settings.ai_review_month_limit_usd)
    # The client goes into PaidCalls and nowhere else.
    calls = PaidCalls(session_factory, _ADAPTERS[model.provider](key), limits)
    _log.info(
        "ai_review_configured",
        provider=model.provider,
        model=model.name,
        public_code_only=model.public_code_only,
    )
    return Reviewer(calls, model.name, settings.ai_review_effort, model.public_code_only)


def create_review_stages(
    session_factory: sessionmaker[Session],
    targets: RunTargets,
    github: GitHubAppClient,
    publisher: CheckPublisher,
    reviewer: Reviewer | None,
) -> tuple[Stage, ...]:
    """Return the stages for one execution, sharing one new workspace."""
    preparation = Preparation(targets, github)
    review = ReviewSteps(session_factory, preparation, reviewer, publisher.confirm_wanted)

    def publish(run_id: int) -> dict[str, Any]:
        output = describe(preparation.result(run_id), review.result(run_id))
        return publisher.publish_result(run_id, output)

    return create_stages(
        {
            "open_check": publisher.open_check,
            "resolve_config": preparation.resolve_config,
            "compute_scope": preparation.compute_scope,
            "build_context": preparation.build_context,
            "primary_review": review.primary_review,
            "finalize_findings": review.finalize_findings,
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
        reviewer = create_reviewer(settings, session_factory)
        new_stages = partial(
            create_review_stages, session_factory, targets, github, publisher, reviewer
        )
        declare_actor(broker, session_factory, new_stages=new_stages)
        declare_close_actor(broker, publisher.close_check)
    dramatiq.set_broker(broker)
    _log.info("worker_started")
