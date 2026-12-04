"""Web application factory for the ``api`` process.

Responsibility:
    Assemble the FastAPI application: lifespan (logging, database engine),
    request-context middleware, and routers.

Owns:
    ``create_app``, the startup/shutdown lifecycle, and ``RequestContextMiddleware``.

Does not own:
    Endpoint logic (routers such as ``health``), settings parsing (``settings``),
    or the logging pipeline itself (``log``).

Boundaries:
    Nothing happens at import time. Run with
    ``uvicorn review_agent.main:create_app --factory --no-access-log`` (the
    container's default command).
"""

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from review_agent import health
from review_agent.db.engine import create_db_engine, create_session_factory
from review_agent.log import bind_request_id, clear_request_context, configure_logging, get_logger
from review_agent.settings import Environment, Settings, get_settings
from review_agent.webhooks import router as webhooks_router

REQUEST_ID_HEADER = "X-Request-ID"

# Platforms probe these every few seconds; successful probes log at DEBUG so they do
# not flood the logs. Failed probes still log at INFO.
_PROBE_PATHS = frozenset({"/healthz", "/readyz"})

_log = get_logger(__name__)


class RequestContextMiddleware:
    """Bind a request ID for every HTTP request, echo it, and log one summary line.

    Written as plain ASGI rather than Starlette's ``BaseHTTPMiddleware``, which has
    known problems with context variables and streaming responses.

    Side effects:
        Sets ``X-Request-ID`` on every response and logs ``request_finished`` with
        method, path (never the query string, which can carry tokens), status and
        duration; successful health probes log at DEBUG to avoid flooding the
        logs. The logging context is cleared when the request ends, so values
        cannot leak into the next request handled by the same worker.
    """

    def __init__(self, app: ASGIApp) -> None:
        """Wrap ``app``."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle one ASGI event; non-HTTP scopes (lifespan) pass straight through."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = bind_request_id(Headers(scope=scope).get(REQUEST_ID_HEADER))
        started = time.perf_counter()
        status_code = 500  # reported if the app fails before sending a response

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            quiet = scope["path"] in _PROBE_PATHS and status_code < 400
            emit = _log.debug if quiet else _log.info
            emit(
                "request_finished",
                method=scope["method"],
                path=scope["path"],
                status=status_code,
                duration_ms=round((time.perf_counter() - started) * 1000, 1),
            )
            clear_request_context()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the API application.

    Args:
        settings: Explicit settings (tests); defaults to ``get_settings()``, which
            reads the environment and fails fast if configuration is invalid.

    The database engine is created at startup and disposed of at shutdown. It
    connects lazily, so the process starts even while the database is briefly
    down; ``/readyz`` reports that state. Interactive API docs are served only in
    development, so other environments do not publish a map of the API.
    """
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings)
        engine = create_db_engine(settings)
        app.state.engine = engine
        app.state.session_factory = create_session_factory(engine)
        _log.info("api_started", app_env=settings.app_env.value)
        try:
            yield
        finally:
            engine.dispose()
            _log.info("api_stopped")

    is_development = settings.app_env is Environment.DEVELOPMENT
    app = FastAPI(
        title="AI Code Review Agent",
        lifespan=lifespan,
        docs_url="/docs" if is_development else None,
        redoc_url=None,
        openapi_url="/openapi.json" if is_development else None,
    )
    app.state.settings = settings
    app.add_middleware(RequestContextMiddleware)
    app.include_router(health.router)
    app.include_router(webhooks_router.router)
    return app
