"""Fixtures for integration tests that need a real PostgreSQL server.

One disposable ``postgres:17`` container is started per test session through
testcontainers and removed afterwards. Docker must be running; these tests fail
rather than skip when it is not, so a broken CI environment cannot look green.
Run ``pytest -m "not integration"`` to deliberately skip them.
"""

from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, text
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.rabbitmq import RabbitMqContainer

from review_agent.db.engine import create_db_engine
from review_agent.settings import Settings

POSTGRES_IMAGE = "postgres:17-alpine"
RABBITMQ_IMAGE = "rabbitmq:4-management-alpine"
PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Every application table, children first. Extend when a migration adds tables.
APP_TABLES = (
    "review_stages",
    "review_runs",
    "outbox_messages",
    "audit_events",
    "pull_requests",
    "repositories",
    "installations",
    "webhook_deliveries",
)


def alembic_config(database_url: str) -> Config:
    """Alembic config that targets ``database_url`` without touching settings or .env."""
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_url"] = database_url
    return config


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


@pytest.fixture
def alembic_cfg(postgres_url: str) -> Config:
    return alembic_config(postgres_url)


@pytest.fixture
def app_tables() -> tuple[str, ...]:
    return APP_TABLES


@pytest.fixture
def migrated_engine(postgres_url: str, engine: Engine) -> Iterator[Engine]:
    """An engine on a database migrated to head, emptied after each test.

    Upgrading is idempotent, so this works whatever state an earlier test (such as
    the migration round trip, which ends at base) left behind.
    """
    command.upgrade(alembic_config(postgres_url), "head")
    yield engine
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {', '.join(APP_TABLES)} RESTART IDENTITY"))


@pytest.fixture(scope="session")
def rabbitmq() -> Iterator[RabbitMqContainer]:
    with RabbitMqContainer(RABBITMQ_IMAGE) as container:
        yield container


@pytest.fixture(scope="session")
def rabbitmq_url(rabbitmq: RabbitMqContainer) -> str:
    params = rabbitmq.get_connection_params()
    return f"amqp://guest:guest@{params.host}:{params.port}/%2F"
