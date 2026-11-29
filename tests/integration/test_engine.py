"""Integration tests for review_agent.db.engine against real PostgreSQL."""

from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from review_agent.db.engine import create_db_engine, create_session_factory, transaction
from review_agent.settings import Settings

pytestmark = pytest.mark.integration


class _BoomError(Exception):
    """Raised inside a transaction to prove rollback."""


@pytest.fixture
def scratch_table(engine: Engine) -> Iterator[None]:
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE scratch (id integer PRIMARY KEY, note text NOT NULL)"))
    yield
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE scratch"))


def _row_count(engine: Engine) -> int:
    with engine.connect() as conn:
        count: int = conn.execute(text("SELECT count(*) FROM scratch")).scalar_one()
        return count


@pytest.mark.usefixtures("scratch_table")
def test_transaction_commits_when_the_block_succeeds(engine: Engine) -> None:
    factory = create_session_factory(engine)

    with transaction(factory) as session:
        session.execute(text("INSERT INTO scratch VALUES (1, 'kept')"))

    assert _row_count(engine) == 1


def _two_writes_then_failure(factory: sessionmaker[Session]) -> None:
    with transaction(factory) as session:
        session.execute(text("INSERT INTO scratch VALUES (1, 'first')"))
        session.execute(text("INSERT INTO scratch VALUES (2, 'second')"))
        raise _BoomError


@pytest.mark.usefixtures("scratch_table")
def test_transaction_rolls_back_every_write_and_reraises(engine: Engine) -> None:
    factory = create_session_factory(engine)

    with pytest.raises(_BoomError):
        _two_writes_then_failure(factory)

    assert _row_count(engine) == 0


def test_connections_identify_the_app_and_cap_statement_time(engine: Engine) -> None:
    with engine.connect() as conn:
        assert conn.execute(text("SHOW application_name")).scalar_one() == "review-agent"
        assert conn.execute(text("SHOW statement_timeout")).scalar_one() == "30s"


def test_statement_timeout_cancels_runaway_queries(db_settings: Settings) -> None:
    engine = create_db_engine(db_settings, statement_timeout_ms=200)
    try:
        with pytest.raises(OperationalError, match="statement timeout"), engine.connect() as conn:
            conn.execute(text("SELECT pg_sleep(2)"))
    finally:
        engine.dispose()


def test_migrations_can_disable_the_statement_timeout(db_settings: Settings) -> None:
    engine = create_db_engine(db_settings, statement_timeout_ms=None)
    try:
        with engine.connect() as conn:
            assert conn.execute(text("SHOW statement_timeout")).scalar_one() == "0"
    finally:
        engine.dispose()
