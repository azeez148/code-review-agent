"""Integration tests: run, stage, outbox and audit constraints on real PostgreSQL."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from review_agent.audit.events import record_audit
from review_agent.audit.models import AuditEvent
from review_agent.db.engine import create_session_factory, transaction
from review_agent.github.models import Installation, PullRequest, Repository
from review_agent.log import bind_request_id
from review_agent.runs.models import OutboxMessage, ReviewRun, ReviewStage

pytestmark = pytest.mark.integration


@pytest.fixture
def factory(migrated_engine: Engine) -> sessionmaker[Session]:
    return create_session_factory(migrated_engine)


@pytest.fixture
def pr_id(factory: sessionmaker[Session]) -> int:
    installation = Installation(
        github_installation_id=1, github_account_id=2, account_login="acme", account_type="User"
    )
    repository = Repository(
        installation=installation, github_repo_id=3, full_name="acme/w", is_private=True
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
        head_ref="feature",
        head_sha="b" * 40,
        github_updated_at=datetime.now(UTC),
    )
    with transaction(factory) as session:
        session.add(pr)
        session.flush()
        return pr.id


def new_run(pr_id: int, key: str, **overrides: object) -> ReviewRun:
    values: dict[str, object] = {
        "pull_request_id": pr_id,
        "head_sha": "b" * 40,
        "base_sha": "a" * 40,
        "trigger": "pull_request",
        "idempotency_key": key,
    }
    values.update(overrides)
    return ReviewRun(**values)


def save(factory: sessionmaker[Session], *rows: object) -> None:
    with transaction(factory) as session:
        session.add_all(rows)


def execute(engine: Engine, sql: str) -> None:
    with engine.begin() as conn:
        conn.execute(text(sql))


def test_a_new_run_starts_queued_with_safe_defaults(
    factory: sessionmaker[Session], pr_id: int
) -> None:
    save(factory, new_run(pr_id, "k1"))

    with transaction(factory) as session:
        run = session.scalars(select(ReviewRun)).one()
        assert (run.status, run.outcome, run.partial, run.attempt) == ("queued", None, False, 0)
        assert run.lease_owner is None


def test_only_one_active_run_per_pull_request(factory: sessionmaker[Session], pr_id: int) -> None:
    save(factory, new_run(pr_id, "k1"))

    with pytest.raises(IntegrityError, match="uq_review_runs_one_active_per_pr"):
        save(factory, new_run(pr_id, "k2"))


def test_finished_runs_do_not_block_a_new_active_run(
    factory: sessionmaker[Session], pr_id: int
) -> None:
    finished = datetime.now(UTC)
    save(
        factory,
        new_run(pr_id, "k1", status="completed", outcome="passed", finished_at=finished),
        new_run(pr_id, "k2", status="superseded", finished_at=finished),
    )

    save(factory, new_run(pr_id, "k3"))  # allowed: the others are no longer active


def test_idempotency_key_is_unique(factory: sessionmaker[Session], pr_id: int) -> None:
    finished = datetime.now(UTC)
    save(factory, new_run(pr_id, "same", status="cancelled", finished_at=finished))

    with pytest.raises(IntegrityError, match="uq_review_runs_idempotency_key"):
        save(factory, new_run(pr_id, "same"))


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"status": "completed", "finished_at": datetime.now(UTC)}, "outcome_matches_status"),
        ({"outcome": "passed"}, "outcome_matches_status"),
        ({"status": "failed"}, "finished_when_terminal"),
        ({"lease_owner": "worker-1"}, "lease_pair"),
        ({"status": "paused"}, "status_valid"),
        ({"trigger": "cron"}, "trigger_valid"),
    ],
)
def test_run_consistency_constraints(
    factory: sessionmaker[Session], pr_id: int, overrides: dict[str, object], constraint: str
) -> None:
    with pytest.raises(IntegrityError, match=constraint):
        save(factory, new_run(pr_id, "k1", **overrides))


def test_stage_names_are_unique_within_a_run(factory: sessionmaker[Session], pr_id: int) -> None:
    save(factory, new_run(pr_id, "k1"))
    with transaction(factory) as session:
        run_id = session.scalars(select(ReviewRun.id)).one()
    save(factory, ReviewStage(run_id=run_id, name="resolve_config", position=0))

    with pytest.raises(IntegrityError, match="uq_review_stages_run_id_name"):
        save(factory, ReviewStage(run_id=run_id, name="resolve_config", position=1))


def test_outbox_message_defaults(factory: sessionmaker[Session]) -> None:
    save(factory, OutboxMessage(topic="review_run", payload={"run_id": 1}))

    with transaction(factory) as session:
        message = session.scalars(select(OutboxMessage)).one()
        assert (message.published_at, message.attempts) == (None, 0)
        assert message.available_at is not None


def test_record_audit_stores_context_and_redacts_details(factory: sessionmaker[Session]) -> None:
    bind_request_id("req-123")
    with transaction(factory) as session:
        record_audit(
            session,
            action="review_run_created",
            resource_type="review_run",
            resource_id=7,
            github_installation_id=187841129,
            details={"head_sha": "b" * 40, "api_key": "should-be-hidden"},
        )

    with transaction(factory) as session:
        event = session.scalars(select(AuditEvent)).one()
        assert (event.action, event.resource_id, event.correlation_id) == (
            "review_run_created",
            "7",
            "req-123",
        )
        assert event.details == {"head_sha": "b" * 40, "api_key": "[REDACTED]"}


def test_audit_rows_commit_and_roll_back_with_the_change(factory: sessionmaker[Session]) -> None:
    class _AbortError(Exception):
        pass

    def change_then_fail() -> None:
        with transaction(factory) as session:
            record_audit(session, action="x", resource_type="t", resource_id=1)
            raise _AbortError

    with pytest.raises(_AbortError):
        change_then_fail()

    with transaction(factory) as session:
        assert session.scalars(select(AuditEvent)).all() == []


@pytest.mark.parametrize(
    "statement", ["UPDATE audit_events SET action = 'tampered'", "DELETE FROM audit_events"]
)
def test_audit_events_are_append_only(
    factory: sessionmaker[Session], migrated_engine: Engine, statement: str
) -> None:
    with transaction(factory) as session:
        record_audit(session, action="x", resource_type="t", resource_id=1)

    with pytest.raises(DBAPIError, match="append-only"):
        execute(migrated_engine, statement)


def test_unknown_audit_values_fail_before_reaching_the_database(
    factory: sessionmaker[Session],
) -> None:
    with pytest.raises(ValueError, match="actor_type"), transaction(factory) as session:
        record_audit(session, action="x", resource_type="t", resource_id=1, actor_type="robot")
