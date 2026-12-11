"""HTTP endpoint that receives GitHub webhook deliveries.

Responsibility:
    Apply the intake checks in cost order (size, signature, headers, JSON) and map
    the result to the response GitHub sees.

Owns:
    ``POST /webhooks/github``, the body size cap, header validation, and the
    status codes: 202 accepted or ignored, 200 duplicate, 400, 401, 413, 503.

Does not own:
    Deduplication and storage (``webhooks.intake``), signature maths
    (``webhooks.signature``), or turning events into state (``webhooks.handlers``).

Boundaries:
    The endpoint is public. Nothing is parsed or stored before the signature is
    verified, so an unauthenticated request costs at most one bounded read and one
    HMAC. Payload content is never logged. No outbound GitHub calls happen here,
    because GitHub expects an answer within 10 seconds (ADR-0008).
"""

import json
import re
from typing import Final

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

from review_agent.dependencies import SessionFactoryDep, SettingsDep
from review_agent.log import get_logger
from review_agent.settings import Settings
from review_agent.webhooks.handlers import process_delivery
from review_agent.webhooks.intake import Delivery, IntakeOutcome, ignore_reason, record_delivery
from review_agent.webhooks.signature import SIGNATURE_HEADER, is_valid_signature

# Unreachable, restarting or overloaded. Other database errors are bugs: they stay a 500.
_DATABASE_UNAVAILABLE: Final = (OperationalError, InterfaceError, PoolTimeoutError)

# GitHub caps payloads at 25 MB; real ones for our events are far smaller. The body is
# read before it can be authenticated, so this cap bounds what a stranger can make us hold.
MAX_BODY_BYTES: Final = 5 * 1024 * 1024
EVENT_HEADER: Final = "X-GitHub-Event"
DELIVERY_HEADER: Final = "X-GitHub-Delivery"

_DELIVERY_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
_EVENT_NAME = re.compile(r"[a-z_]{1,64}")

_log = get_logger(__name__)

router = APIRouter(tags=["webhooks"])


class _BodyTooLargeError(Exception):
    """The request body exceeded ``MAX_BODY_BYTES``."""


async def _read_body_limited(request: Request, limit: int) -> bytes:
    """Read the body, refusing anything larger than ``limit`` bytes.

    The declared ``Content-Length`` is checked first (cheap), then the actual bytes
    are counted while streaming, because a client can lie about the length or send
    no length at all.
    """
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise _BodyTooLargeError
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise _BodyTooLargeError
        chunks.append(chunk)
    return b"".join(chunks)


def _response(status_code: int, outcome: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"status": outcome})


@router.post("/webhooks/github")
async def receive_github_webhook(
    request: Request, settings: SettingsDep, session_factory: SessionFactoryDep
) -> JSONResponse:
    """Authenticate, deduplicate, record and process one GitHub delivery."""
    secret = settings.github_webhook_secret
    if secret is None:
        # Never accept unverifiable deliveries; this is a deployment problem, not GitHub's.
        _log.error("webhook_rejected", reason="webhook_secret_not_configured")
        return _response(status.HTTP_503_SERVICE_UNAVAILABLE, "not_configured")

    try:
        body = await _read_body_limited(request, MAX_BODY_BYTES)
    except _BodyTooLargeError:
        _log.warning("webhook_rejected", reason="body_too_large")
        return _response(status.HTTP_413_CONTENT_TOO_LARGE, "too_large")

    if not is_valid_signature(
        secret.get_secret_value(), body, request.headers.get(SIGNATURE_HEADER)
    ):
        _log.warning("webhook_rejected", reason="invalid_signature")
        return _response(status.HTTP_401_UNAUTHORIZED, "invalid_signature")

    delivery_id = request.headers.get(DELIVERY_HEADER, "")
    event = request.headers.get(EVENT_HEADER, "")
    if not _DELIVERY_ID.fullmatch(delivery_id) or not _EVENT_NAME.fullmatch(event):
        _log.warning("webhook_rejected", reason="invalid_headers")
        return _response(status.HTTP_400_BAD_REQUEST, "invalid_headers")

    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        _log.warning("webhook_rejected", reason="invalid_json", delivery_id=delivery_id)
        return _response(status.HTTP_400_BAD_REQUEST, "invalid_json")

    delivery = Delivery(delivery_id=delivery_id, event=event, payload=payload)
    try:
        return await _record_and_process(delivery, settings, session_factory)
    except _DATABASE_UNAVAILABLE as exc:
        # The type only: driver messages name hosts, and a traceback would add nothing.
        _log.error(
            "webhook_rejected",
            reason="database_unavailable",
            error_type=type(exc).__name__,
            delivery_id=delivery_id,
        )
        return _response(status.HTTP_503_SERVICE_UNAVAILABLE, "unavailable")


async def _record_and_process(
    delivery: Delivery, settings: Settings, session_factory: sessionmaker[Session]
) -> JSONResponse:
    outcome = await run_in_threadpool(
        record_delivery, session_factory, delivery, bot_login=settings.github_bot_login
    )
    # Not "event=": structlog's first parameter is already named ``event`` (the log
    # message), so that keyword would raise TypeError at runtime. mypy caught it.
    _log.info(
        "webhook_recorded",
        delivery_id=delivery.delivery_id,
        github_event=delivery.event,
        action=delivery.action,
        outcome=outcome.value,
        ignore_reason=ignore_reason(delivery, settings.github_bot_login),
    )
    if outcome is IntakeOutcome.DUPLICATE:
        return _response(status.HTTP_200_OK, outcome.value)

    if outcome is IntakeOutcome.ACCEPTED:
        # Persist first (above, committed), process second. Processing failures are
        # recorded as "failed" for replay; the response stays 202 because the delivery
        # *was* accepted, and a GitHub redelivery would only be seen as a duplicate.
        result = await run_in_threadpool(
            process_delivery,
            session_factory,
            delivery,
            review_repositories=settings.review_repositories,
        )
        _log.info(
            "webhook_processed",
            delivery_id=delivery.delivery_id,
            github_event=delivery.event,
            status=result.status,
            error_type=result.error_type,
        )
    return _response(status.HTTP_202_ACCEPTED, outcome.value)
