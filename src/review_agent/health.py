"""Liveness and readiness endpoints for the platform's health probes.

Responsibility:
    Tell the hosting platform whether this process is alive (``/healthz``) and
    whether it can serve traffic right now (``/readyz``).

Owns:
    The health router, the response model, and the bounded database readiness check.

Does not own:
    Engine creation and disposal (``main`` lifespan, ``db.engine``), or deeper
    dependency checks (RabbitMQ is added in Phase 3).

Boundaries:
    ``/healthz`` never touches dependencies: a database outage must not make the
    platform restart every API process. ``/readyz`` answers within
    ``READINESS_TIMEOUT_S`` and never exposes error details; those go to the logs.
"""

from concurrent.futures import ThreadPoolExecutor
from typing import Final, Literal

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

from review_agent.log import get_logger

READINESS_TIMEOUT_S: Final = 2.0

# Dedicated, small pool for readiness pings. If the database hangs, at most two
# threads wait on it (each until the engine's connect timeout); further probes time
# out fast instead of piling up threads.
_readiness_executor: Final = ThreadPoolExecutor(max_workers=2, thread_name_prefix="readiness")

_log = get_logger(__name__)

router = APIRouter(tags=["health"])


class HealthStatus(BaseModel):
    """Body of health responses. Deliberately free of error details."""

    status: Literal["ok", "ready", "unavailable"]
    checks: dict[str, Literal["ok", "unavailable"]] = {}


def _ping_database(engine: Engine) -> None:
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))


def database_is_ready(engine: Engine, timeout_s: float = READINESS_TIMEOUT_S) -> bool:
    """Return whether the database answers ``SELECT 1`` within ``timeout_s`` seconds.

    The ping runs on a dedicated thread so the caller stops waiting at the deadline,
    even though the engine's own connect timeout is longer. Failures are logged by
    error type only, because driver messages can include host names.
    """
    future = _readiness_executor.submit(_ping_database, engine)
    try:
        future.result(timeout=timeout_s)
    except TimeoutError:
        _log.warning("readiness_check_failed", dependency="database", reason="timeout")
        return False
    except SQLAlchemyError as exc:
        _log.warning("readiness_check_failed", dependency="database", reason=type(exc).__name__)
        return False
    return True


@router.get("/healthz")
def healthz() -> HealthStatus:
    """Liveness: the process is running and can answer HTTP. Touches no dependency."""
    return HealthStatus(status="ok")


@router.get("/readyz", responses={503: {"model": HealthStatus}})
def readyz(request: Request, response: Response) -> HealthStatus:
    """Readiness: 200 when the database is reachable, otherwise 503 within ~2 seconds."""
    engine: Engine = request.app.state.engine
    if database_is_ready(engine):
        return HealthStatus(status="ready", checks={"database": "ok"})
    response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return HealthStatus(status="unavailable", checks={"database": "unavailable"})
