"""Fixtures for integration tests that need a real PostgreSQL server.

One disposable ``postgres:17`` container is started per test session through
testcontainers and removed afterwards. Docker must be running; these tests fail
rather than skip when it is not, so a broken CI environment cannot look green.
Run ``pytest -m "not integration"`` to deliberately skip them.
"""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import respx
from alembic import command
from alembic.config import Config
from pydantic import SecretStr
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.rabbitmq import RabbitMqContainer

from review_agent.db.engine import create_db_engine, create_session_factory, transaction
from review_agent.github.client import API_BASE_URL, GitHubAppClient
from review_agent.github.models import Installation, PullRequest, Repository
from review_agent.runs.models import ReviewRun
from review_agent.runs.service import sync_runs
from review_agent.settings import Settings
from tests.integration.fake_repository import FakeRepository

POSTGRES_IMAGE = "postgres:17-alpine"
RABBITMQ_IMAGE = "rabbitmq:4-management-alpine"
PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Every application table, children first. Extend when a migration adds tables.
APP_TABLES = (
    "finding_observations",
    "model_invocations",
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


@pytest.fixture
def factory(migrated_engine: Engine) -> sessionmaker[Session]:
    return create_session_factory(migrated_engine)


@pytest.fixture
def run_id(factory: sessionmaker[Session]) -> int:
    """A queued run with its outbox message, created the way production does."""
    installation = Installation(
        github_installation_id=77, github_account_id=2, account_login="a", account_type="User"
    )
    repository = Repository(
        installation=installation, github_repo_id=3, full_name="a/w", is_private=True
    )
    pr = PullRequest(
        repository=repository,
        number=1,
        github_pr_id=4,
        author_login="octocat",
        author_type="User",
        state="open",
        is_draft=False,
        is_fork=False,
        merged=False,
        base_ref="main",
        base_sha="a" * 40,
        head_ref="f",
        head_sha="b" * 40,
        github_updated_at=datetime.now(UTC),
    )
    with transaction(factory) as session:
        session.add(pr)
        session.flush()
        run = sync_runs(session, pr.id, github_installation_id=77, review_repositories={"a/w"})
        assert run is not None
        return run.id


@pytest.fixture
def client(rsa_private_key_pem: str) -> Iterator[GitHubAppClient]:
    with GitHubAppClient(issuer="4242", private_key_pem=SecretStr(rsa_private_key_pem)) as client:
        yield client


@pytest.fixture
def repository(factory: sessionmaker[Session], run_id: int) -> Iterator[FakeRepository]:
    """The repository and pull request of ``run_id``, on a fake GitHub."""
    with transaction(factory) as session:
        base_sha = session.get_one(ReviewRun, run_id).base_sha
    with respx.mock(base_url=API_BASE_URL, assert_all_called=False) as router:
        yield FakeRepository(router, base_sha)
