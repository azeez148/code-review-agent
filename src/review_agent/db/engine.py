"""Engine, connection pool, session factory and the transaction helper.

Responsibility:
    Turn ``Settings`` into a configured SQLAlchemy engine and session factory, and
    define the one sanctioned way to run a unit of work: ``transaction()``.

Owns:
    Pool sizing, connection timeouts, the per-statement timeout, and session
    defaults.

Does not own:
    Schema (``base`` and Alembic migrations), queries, or readiness checks (the
    web app's ``/readyz`` in Phase 1, Task 4).

Boundaries:
    One engine per process. Create it at process start and dispose of it at
    shutdown; never create engines per request.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Final

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from review_agent.settings import Settings

APPLICATION_NAME: Final = "review-agent"

# Pool sizing per process. Workers scale by adding processes (ADR-0004), so each pool
# stays small; total connections = processes x (POOL_SIZE + MAX_OVERFLOW).
POOL_SIZE: Final = 5
MAX_OVERFLOW: Final = 5
POOL_TIMEOUT_S: Final = 10  # fail fast when the pool is exhausted instead of queueing forever
POOL_RECYCLE_S: Final = 1800  # retire connections before firewalls or proxies drop them
CONNECT_TIMEOUT_S: Final = 5
DEFAULT_STATEMENT_TIMEOUT_MS: Final = 30_000


def create_db_engine(
    settings: Settings,
    *,
    statement_timeout_ms: int | None = DEFAULT_STATEMENT_TIMEOUT_MS,
    application_name: str = APPLICATION_NAME,
) -> Engine:
    """Create the process-wide engine.

    Args:
        settings: Source of the database URL.
        statement_timeout_ms: PostgreSQL ``statement_timeout`` for every connection,
            so a runaway query cannot hold locks indefinitely. ``None`` disables it,
            which only migrations should do (index builds can legitimately be slow).
        application_name: Shown in ``pg_stat_activity`` to identify our connections.

    The engine does not connect until first use. ``pool_pre_ping`` tests each
    connection before lending it out, so a database restart surfaces as a brief
    reconnect rather than "server closed the connection" errors.
    """
    connect_args: dict[str, object] = {
        "connect_timeout": CONNECT_TIMEOUT_S,
        "application_name": application_name,
    }
    if statement_timeout_ms is not None:
        connect_args["options"] = f"-c statement_timeout={statement_timeout_ms}"

    return create_engine(
        settings.database_url.get_secret_value(),
        pool_size=POOL_SIZE,
        max_overflow=MAX_OVERFLOW,
        pool_timeout=POOL_TIMEOUT_S,
        pool_recycle=POOL_RECYCLE_S,
        pool_pre_ping=True,
        connect_args=connect_args,
    )


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create the session factory bound to ``engine``.

    ``expire_on_commit=False`` keeps loaded attribute values after commit, so code
    that returns ORM objects from a finished transaction does not trigger surprise
    queries (or errors, once the session is closed).
    """
    return sessionmaker(bind=engine, expire_on_commit=False)


@contextmanager
def transaction(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """Run one unit of work: commit on success, roll back and re-raise on error.

    This is the only place application code should obtain a session for writes.
    Service functions call it; routes and query helpers receive the session and
    never commit themselves, so a multi-step change (for example "insert run and
    outbox row") is all-or-nothing.

    Example:
        with transaction(session_factory) as session:
            session.add(run)
            session.add(outbox_message)
    """
    with session_factory.begin() as session:
        yield session
