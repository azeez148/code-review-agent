"""Fixtures for integration tests that need a real PostgreSQL server.

One disposable ``postgres:17`` container is started per test session through
testcontainers and removed afterwards. Docker must be running; these tests fail
rather than skip when it is not, so a broken CI environment cannot look green.
Run ``pytest -m "not integration"`` to deliberately skip them.
"""

from collections.abc import Iterator

import pytest
from sqlalchemy import Engine
from testcontainers.community.postgres import PostgresContainer

from review_agent.db.engine import create_db_engine
from review_agent.settings import Settings

POSTGRES_IMAGE = "postgres:17-alpine"


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    with PostgresContainer(POSTGRES_IMAGE, driver="psycopg") as container:
        yield container.get_connection_url()


@pytest.fixture(scope="session")
def db_settings(postgres_url: str) -> Settings:
    return Settings(_env_file=None, database_url=postgres_url)


@pytest.fixture
def engine(db_settings: Settings) -> Iterator[Engine]:
    engine = create_db_engine(db_settings)
    yield engine
    engine.dispose()
