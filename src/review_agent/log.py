"""Structured logging: JSON output, secret redaction and request-ID context.

Responsibility:
    Configure one logging pipeline for the whole process, so lines from our code
    (structlog) and from libraries such as uvicorn and SQLAlchemy (stdlib
    ``logging``) share one format and pass through the same redaction step.

Owns:
    ``configure_logging``, the ``redact_secrets`` processor, ``redact_text``, and
    the request-ID helpers built on ``contextvars``.

Does not own:
    The audit trail (``audit`` module, ADR-0015), which is a database record and
    not a log. HTTP middleware that calls ``bind_request_id`` belongs to the web
    app (Phase 1, Task 4).

Boundaries:
    Redaction is a safety net, not permission to log secrets. Code must still
    avoid passing secrets, request bodies or auth headers to the logger
    (ADR-0016).
"""

import logging
import re
import sys
import uuid
from collections.abc import Mapping

import structlog
from structlog.typing import EventDict, Processor, WrappedLogger

from review_agent.settings import LogFormat, Settings

REDACTED = "[REDACTED]"

# Key-based redaction. A key is sensitive when one of these words appears as a whole
# underscore-separated part, so "access_token" and "db_password" match, but
# "input_tokens" (a cost metric we need to keep) does not.
_SENSITIVE_KEY = re.compile(
    r"(^|_)(password|passwd|secret|token|api_?key|private_?key|authorization|"
    r"cookie|signature|credentials?)($|_)",
)

# Pattern-based redaction for secrets embedded in free text.
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
        re.DOTALL,
    ),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"),  # GitHub tokens
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),  # GitHub fine-grained PATs
    re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}"),  # Anthropic (sk-ant-...) and OpenAI keys
    re.compile(r"\bAIza[0-9A-Za-z_\-]{35}"),  # Google API keys
    re.compile(r"\bAQ\.[0-9A-Za-z_\-]{20,}"),  # Google API keys made since May 2026
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/\-]+=*"),
)
# user:password@ inside any URL. Every repetition is bounded: with "*", a long dotted
# word made each starting letter rescan to its end, and one line took minutes.
_URL_CREDENTIALS = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]{0,31}://)[^/\s:@]{1,256}:[^/\s@]{1,256}@")

_MAX_DEPTH = 8

# Inbound request IDs are only trusted if short and made of safe characters; this
# blocks log injection (newlines, fake JSON) through the X-Request-ID header.
_SAFE_REQUEST_ID = re.compile(r"[A-Za-z0-9._\-]{1,128}")


def redact_text(text: str) -> str:
    """Replace secret-shaped substrings in ``text`` with ``[REDACTED]``."""
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(REDACTED, text)
    return _URL_CREDENTIALS.sub(rf"\g<1>{REDACTED}@", text)


def _is_sensitive_key(key: object) -> bool:
    return isinstance(key, str) and bool(_SENSITIVE_KEY.search(key.lower().replace("-", "_")))


def _redact_value(value: object, depth: int = 0) -> object:
    """Recursively redact strings, mappings and sequences; other types pass through.

    Recursion stops at ``_MAX_DEPTH`` and replaces deeper content, so a
    self-referencing or huge structure cannot stall logging.
    """
    if depth > _MAX_DEPTH:
        return REDACTED
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {
            k: REDACTED if _is_sensitive_key(k) else _redact_value(v, depth + 1)
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [_redact_value(item, depth + 1) for item in value]
    return value


def redact_structure(value: object) -> object:
    """Redact secret-looking keys and values inside a JSON-like structure.

    The same rules as the log pipeline, for other places that persist free-form data
    (the audit trail's ``details``).
    """
    return _redact_value(value)


def redact_secrets(_logger: WrappedLogger, _method_name: str, event_dict: EventDict) -> EventDict:
    """Structlog processor that redacts sensitive keys and secret-shaped values.

    It runs after exception formatting, so tracebacks are scrubbed too.
    """
    return {
        key: REDACTED if _is_sensitive_key(key) else _redact_value(value)
        for key, value in event_dict.items()
    }


class _CurrentStdout:
    """File-like target that always writes to the *current* ``sys.stdout``.

    A handler built with ``StreamHandler(sys.stdout)`` keeps the stream object that
    existed at configuration time. Anything that swaps stdout later (pytest's output
    capture, some process managers) would then receive nothing, or hit a closed
    stream. Resolving ``sys.stdout`` on every write avoids that and costs nothing.
    """

    def write(self, text: str) -> int:
        """Write ``text`` to the current stdout."""
        return sys.stdout.write(text)

    def flush(self) -> None:
        """Flush the current stdout."""
        sys.stdout.flush()


def configure_logging(settings: Settings) -> None:
    """Install the process-wide logging pipeline. Call once at process start.

    Side effects:
        Replaces the root logger's handlers with a single stdout handler and
        reconfigures structlog globally. Writing to stdout (not files) follows the
        container convention: the platform collects and ships the stream.
    """
    shared: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
    ]
    renderer: Processor = (
        structlog.processors.JSONRenderer()
        if settings.log_format is LogFormat.JSON
        else structlog.dev.ConsoleRenderer()
    )

    structlog.configure(
        processors=[*shared, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            redact_secrets,
            renderer,
        ],
    )
    handler = logging.StreamHandler(_CurrentStdout())
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(settings.log_level)

    # Some libraries log sensitive detail below WARNING, so they stay at WARNING
    # regardless of the global level (enable one deliberately and locally to debug):
    # - sqlalchemy.engine prints SQL with bound parameter values (code, tokens);
    # - httpx/httpcore print full request URLs, including query strings;
    # - anthropic and google.genai print whole requests: the prompt, with the code under
    #   review. The second one also prints the key.
    for noisy in (
        "sqlalchemy.engine",
        "httpx",
        "httpcore",
        "httpx2",
        "httpcore2",
        "anthropic",
        "google",
        "google_genai",
    ):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    # pika logs several tracebacks per failed connection attempt; the relay already
    # reports each failure in one line.
    logging.getLogger("pika").setLevel(logging.CRITICAL)

    # uvicorn installs its own handlers before our app starts. Hand its server loggers
    # to the root pipeline so their lines are JSON and redacted too.
    for name in ("uvicorn", "uvicorn.error"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True

    # uvicorn's access log must stay off: it logs the full request line, including
    # query strings that can carry tokens. RequestContextMiddleware's request_finished
    # line replaces it. uvicorn decides per connection via ``hasHandlers()``, which
    # also looks at ancestors, so propagating to our root handler would silently turn
    # it back on despite --no-access-log. No handlers and no propagation keeps it off.
    access_logger = logging.getLogger("uvicorn.access")
    access_logger.handlers.clear()
    access_logger.propagate = False


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    """Return a structlog logger; bound context (e.g. request_id) is added automatically."""
    logger: structlog.stdlib.BoundLogger = structlog.stdlib.get_logger(name)
    return logger


def bind_request_id(incoming: str | None = None) -> str:
    """Bind a request ID to the current context and return it.

    An inbound ID (for example from ``X-Request-ID``) is reused only when it
    matches a safe pattern; otherwise a new random ID is generated, so callers
    cannot inject arbitrary text into logs.
    """
    request_id = incoming if incoming and _SAFE_REQUEST_ID.fullmatch(incoming) else uuid.uuid4().hex
    structlog.contextvars.bind_contextvars(request_id=request_id)
    return request_id


def clear_request_context() -> None:
    """Remove all context-bound values; call when a request or job finishes."""
    structlog.contextvars.clear_contextvars()
