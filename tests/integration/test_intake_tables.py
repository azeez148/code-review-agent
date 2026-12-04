"""Integration tests: constraints on the intake tables, against real PostgreSQL."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from review_agent.db.base import Base
from review_agent.db.engine import create_session_factory, transaction
from review_agent.github.models import Installation, PullRequest, Repository

pytestmark = pytest.mark.integration


@pytest.fixture
def factory(migrated_engine: Engine) -> sessionmaker[Session]:
    return create_session_factory(migrated_engine)


def make_installation(github_id: int = 1001) -> Installation:
    return Installation(
        github_installation_id=github_id,
        github_account_id=5000 + github_id,
        account_login=f"acme-{github_id}",
        account_type="Organization",
    )


def make_repository(installation: Installation, github_id: int = 2001) -> Repository:
    return Repository(
        installation=installation,
        github_repo_id=github_id,
        full_name=f"acme/repo-{github_id}",
        default_branch="main",
        is_private=True,
    )


def make_pull_request(
    repository: Repository, number: int = 1, github_id: int = 3001
) -> PullRequest:
    return PullRequest(
        repository=repository,
        number=number,
        github_pr_id=github_id,
        author_login="octocat",
        author_type="User",
        state="open",
        is_draft=False,
        is_fork=False,
        merged=False,
        base_ref="main",
        base_sha="a" * 40,
        head_ref="feature",
        head_sha="b" * 40,
        github_updated_at=datetime.now(UTC),
    )


def save(factory: sessionmaker[Session], *rows: Base) -> None:
    with transaction(factory) as session:
        session.add_all(rows)


def execute(engine: Engine, sql: str) -> None:
    with engine.begin() as conn:
        conn.execute(text(sql))


def test_ownership_chain_from_pull_request_to_installation(factory: sessionmaker[Session]) -> None:
    installation = make_installation()
    save(factory, make_pull_request(make_repository(installation)))

    with transaction(factory) as session:
        pr = session.scalars(select(PullRequest)).one()
        assert pr.repository.installation.account_login == "acme-1001"
        assert pr.created_at.tzinfo is not None  # timestamptz, set by the database


def test_installation_github_id_is_unique(factory: sessionmaker[Session]) -> None:
    save(factory, make_installation(1001))

    with pytest.raises(IntegrityError, match="uq_installations_github_installation_id"):
        save(factory, make_installation(1001))


def add_pull_request_to_repo(
    factory: sessionmaker[Session], github_repo_id: int, number: int, github_pr_id: int
) -> None:
    with transaction(factory) as session:
        repository = session.scalars(
            select(Repository).where(Repository.github_repo_id == github_repo_id)
        ).one()
        session.add(make_pull_request(repository, number=number, github_id=github_pr_id))


def test_pr_number_is_unique_per_repository_only(factory: sessionmaker[Session]) -> None:
    installation = make_installation()
    repo_a = make_repository(installation, 2001)
    repo_b = make_repository(installation, 2002)
    # The same PR number in two repositories is normal.
    save(factory, make_pull_request(repo_a, 1, 3001), make_pull_request(repo_b, 1, 3002))

    with pytest.raises(IntegrityError, match="uq_pull_requests_repository_id_number"):
        add_pull_request_to_repo(factory, github_repo_id=2001, number=1, github_pr_id=3999)


def test_pull_request_needs_an_existing_repository(migrated_engine: Engine) -> None:
    with pytest.raises(IntegrityError, match="fk_pull_requests_repository_id_repositories"):
        execute(
            migrated_engine,
            "INSERT INTO pull_requests (repository_id, number, github_pr_id, author_login,"
            " author_type, state, is_draft, is_fork, merged, base_ref, base_sha, head_ref,"
            " head_sha, github_updated_at) VALUES (999999, 1, 1, 'x', 'User', 'open', false,"
            " false, false, 'main', 'a', 'f', 'b', now())",
        )


def test_installation_with_repositories_cannot_be_hard_deleted(
    factory: sessionmaker[Session], migrated_engine: Engine
) -> None:
    save(factory, make_repository(make_installation()))

    with pytest.raises(IntegrityError, match="fk_repositories_installation_id_installations"):
        execute(migrated_engine, "DELETE FROM installations")


@pytest.mark.parametrize(
    ("column", "value", "constraint"),
    [
        ("state", "'merged'", "ck_pull_requests_state_valid"),
        ("number", "0", "ck_pull_requests_number_positive"),
    ],
)
def test_pull_request_check_constraints(
    factory: sessionmaker[Session],
    migrated_engine: Engine,
    column: str,
    value: str,
    constraint: str,
) -> None:
    save(factory, make_pull_request(make_repository(make_installation())))

    with pytest.raises(IntegrityError, match=constraint):
        execute(migrated_engine, f"UPDATE pull_requests SET {column} = {value}")  # noqa: S608


def test_delivery_id_is_unique_and_status_defaults_to_received(migrated_engine: Engine) -> None:
    insert = (
        "INSERT INTO webhook_deliveries (delivery_id, event) VALUES ('d6f1c2a0-0000-0000', 'ping')"
    )
    execute(migrated_engine, insert)
    with migrated_engine.connect() as conn:
        status = conn.execute(text("SELECT status FROM webhook_deliveries")).scalar_one()
    assert status == "received"

    with pytest.raises(IntegrityError, match="uq_webhook_deliveries_delivery_id"):
        execute(migrated_engine, insert)


def test_delivery_status_must_be_known(migrated_engine: Engine) -> None:
    with pytest.raises(IntegrityError, match="ck_webhook_deliveries_status_valid"):
        execute(
            migrated_engine,
            "INSERT INTO webhook_deliveries (delivery_id, event, status)"
            " VALUES ('x', 'ping', 'odd')",
        )
