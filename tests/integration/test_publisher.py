"""Integration tests: runs shown as GitHub checks, with GitHub replaced by respx."""

import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from pydantic import SecretStr
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker

from review_agent.audit.models import AuditEvent
from review_agent.db.engine import transaction
from review_agent.github.client import API_BASE_URL, CheckOutput, GitHubAppClient
from review_agent.github.models import PullRequest
from review_agent.runs.models import OutboxMessage, ReviewRun, ReviewStage
from review_agent.runs.pipeline import (
    ExecutionResult,
    Stage,
    StageFailedError,
    create_stages,
    execute_run,
)
from review_agent.runs.publisher import CheckPublisher
from review_agent.runs.service import CLOSE_CHECK_TOPIC
from review_agent.runs.target import RunTargets
from review_agent.runs.worker import create_github_client
from review_agent.settings import Settings
from tests.conftest import GitHubSettingsFactory

pytestmark = pytest.mark.integration

HEAD = "b" * 40
RESULT = CheckOutput("The title", "The summary")
CHECK_ID = 9_000_000_000  # larger than a 32-bit integer, like real ones


class FakeGitHub:
    """One pull request and its checks, behind the HTTP calls the publisher makes."""

    def __init__(self, router: respx.MockRouter) -> None:
        """Register the routes; tests change the attributes to change the answers."""
        self.pr = {"state": "open", "head": {"sha": HEAD}, "updated_at": "2100-01-01T00:00:00Z"}
        self.checks: list[dict[str, Any]] = []
        self.history: list[str] = []
        self.lose_next_update = False
        self.gone = False
        self.before_create: Callable[[], None] = lambda: None
        router.post("/app/installations/77/access_tokens").respond(
            201,
            json={
                "token": "t",
                "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            },
        )
        router.get("/repos/a/w/pulls/1").mock(
            side_effect=lambda _request: httpx.Response(200, json=self.pr)
        )
        router.get(f"/repos/a/w/commits/{HEAD}/check-runs").mock(
            side_effect=lambda _request: httpx.Response(200, json={"check_runs": self.checks})
        )
        router.post("/repos/a/w/check-runs").mock(side_effect=self._create)
        router.patch(f"/repos/a/w/check-runs/{CHECK_ID}").mock(side_effect=self._update)

    def _create(self, request: httpx.Request) -> httpx.Response:
        self.before_create()
        check = {**json.loads(request.content), "id": CHECK_ID, "app": {"id": 4242}}
        self.checks.append(check)
        self.history.append(check["status"])
        return httpx.Response(201, json=check)

    def _update(self, request: httpx.Request) -> httpx.Response:
        if self.gone:
            return httpx.Response(404)
        body = json.loads(request.content)
        self.checks[0].update(body)
        self.history.append(body["conclusion"])
        if self.lose_next_update:
            self.lose_next_update = False
            raise KeyboardInterrupt  # the worker dies after GitHub applied the update
        return httpx.Response(200, json=self.checks[0])


@pytest.fixture
def github() -> Iterator[FakeGitHub]:
    with respx.mock(base_url=API_BASE_URL, assert_all_called=False) as router:
        yield FakeGitHub(router)


@pytest.fixture
def client(rsa_private_key_pem: str) -> Iterator[GitHubAppClient]:
    with GitHubAppClient(issuer="4242", private_key_pem=SecretStr(rsa_private_key_pem)) as client:
        yield client


@pytest.fixture
def publisher(factory: sessionmaker[Session], client: GitHubAppClient) -> CheckPublisher:
    return CheckPublisher(factory, client, RunTargets(factory, {"a/w"}))


def stages_of(publisher: CheckPublisher) -> tuple[Stage, ...]:
    """Only the stages that write to GitHub; ``test_preparation`` covers the others."""
    return create_stages(
        {
            "open_check": publisher.open_check,
            "publish": lambda run_id: publisher.publish_result(run_id, RESULT),
        }
    )


def get_run(factory: sessionmaker[Session]) -> ReviewRun:
    with transaction(factory) as session:
        return session.scalars(select(ReviewRun)).one()


def end_run(factory: sessionmaker[Session], status: str) -> None:
    with transaction(factory) as session:
        session.execute(
            update(ReviewRun).values(
                status=status, finished_at=func.now(), lease_owner=None, lease_expires_at=None
            )
        )


def close_requests(factory: sessionmaker[Session]) -> list[int]:
    with transaction(factory) as session:
        rows = session.scalars(
            select(OutboxMessage).where(OutboxMessage.topic == CLOSE_CHECK_TOPIC)
        )
        return [row.payload["run_id"] for row in rows]


def last_audit(factory: sessionmaker[Session]) -> AuditEvent:
    with transaction(factory) as session:
        return session.scalars(select(AuditEvent).order_by(AuditEvent.id.desc()).limit(1)).one()


def test_a_run_is_shown_in_progress_then_neutral(
    factory: sessionmaker[Session], run_id: int, github: FakeGitHub, publisher: CheckPublisher
) -> None:
    result = execute_run(factory, run_id, "w", stages=stages_of(publisher))

    assert result is ExecutionResult.COMPLETED
    assert github.history == ["in_progress", "neutral"]
    (check,) = github.checks
    assert (check["name"], check["head_sha"]) == ("ai-review", HEAD)
    assert check["external_id"] == f"run-{run_id}"
    assert check["output"] == {"title": "The title", "summary": "The summary"}
    assert get_run(factory).github_check_run_id == CHECK_ID
    assert close_requests(factory) == []


@pytest.mark.parametrize(
    ("change", "status", "reason"),
    [
        ({"head": {"sha": "c" * 40}}, "superseded", "new_head_commit"),
        ({"state": "closed"}, "cancelled", "pull_request_closed"),
    ],
)
def test_no_result_is_published_once_the_pr_moved_on(
    factory: sessionmaker[Session],
    run_id: int,
    github: FakeGitHub,
    publisher: CheckPublisher,
    change: dict[str, Any],
    status: str,
    reason: str,
) -> None:
    github.pr.update(change)  # our database has not heard of this yet

    result = execute_run(factory, run_id, "w", stages=stages_of(publisher))

    assert result is ExecutionResult.STOPPED
    assert github.history == ["in_progress"]  # no result
    assert close_requests(factory) == [run_id]
    publisher.close_check(run_id)
    assert github.history == ["in_progress", "cancelled"]
    run = get_run(factory)
    assert (run.status, run.outcome, run.lease_owner) == (status, None, None)
    event = last_audit(factory)
    assert (event.action, event.outcome) == (f"review_run_{status}", "success")
    assert event.details == {"reason": reason}


def test_an_outdated_answer_from_github_is_retried_not_believed(
    factory: sessionmaker[Session], run_id: int, github: FakeGitHub, publisher: CheckPublisher
) -> None:
    current = dict(github.pr)
    github.pr.update({"head": {"sha": "0" * 40}, "updated_at": "2020-01-01T00:00:00Z"})

    with pytest.raises(StageFailedError, match="OutdatedReadError"):
        execute_run(factory, run_id, "w1", stages=stages_of(publisher))
    assert github.history == ["in_progress"]

    github.pr = current
    result = execute_run(factory, run_id, "w2", stages=stages_of(publisher))
    assert result is ExecutionResult.COMPLETED
    assert github.history == ["in_progress", "neutral"]


def test_a_crash_after_creating_the_check_does_not_create_another(
    factory: sessionmaker[Session], run_id: int, github: FakeGitHub, publisher: CheckPublisher
) -> None:
    publisher.open_check(run_id)
    with transaction(factory) as session:  # as if we died before saving the ID
        session.get_one(ReviewRun, run_id).github_check_run_id = None

    execute_run(factory, run_id, "w", stages=stages_of(publisher))

    assert github.history == ["in_progress", "neutral"]
    assert get_run(factory).github_check_run_id == CHECK_ID


def test_a_crash_after_publishing_ends_in_the_same_result(
    factory: sessionmaker[Session], run_id: int, github: FakeGitHub, publisher: CheckPublisher
) -> None:
    github.lose_next_update = True
    with pytest.raises(KeyboardInterrupt):
        execute_run(factory, run_id, "w1", stages=stages_of(publisher))
    with transaction(factory) as session:
        session.get_one(ReviewRun, run_id).lease_expires_at = datetime(2020, 1, 1, tzinfo=UTC)

    result = execute_run(factory, run_id, "w2", stages=stages_of(publisher))

    assert result is ExecutionResult.COMPLETED
    assert github.history == ["in_progress", "neutral", "neutral"]
    assert len(github.checks) == 1


def test_nothing_is_written_to_a_repository_outside_the_allowlist(
    factory: sessionmaker[Session], run_id: int, github: FakeGitHub, client: GitHubAppClient
) -> None:
    publisher = CheckPublisher(factory, client, RunTargets(factory, {"a/other"}))

    result = execute_run(factory, run_id, "w", stages=stages_of(publisher))

    assert result is ExecutionResult.STOPPED
    assert github.history == []
    assert get_run(factory).status == "cancelled"
    assert last_audit(factory).details == {"reason": "repository_not_enabled"}
    with transaction(factory) as session:
        stage = session.scalars(select(ReviewStage).where(ReviewStage.position == 0)).one()
        assert stage.summary == {"stopped": "repository_not_enabled"}


@pytest.mark.parametrize(
    ("status", "conclusion", "title"),
    [
        ("superseded", "cancelled", "Review stopped"),
        ("cancelled", "cancelled", "Review stopped"),
        ("failed", "neutral", "Review could not finish"),
    ],
)
@pytest.mark.parametrize("id_saved", [True, False])
def test_the_check_of_an_ended_run_is_closed(
    factory: sessionmaker[Session],
    run_id: int,
    github: FakeGitHub,
    publisher: CheckPublisher,
    status: str,
    conclusion: str,
    title: str,
    id_saved: bool,
) -> None:
    publisher.open_check(run_id)
    end_run(factory, status)
    if not id_saved:
        with transaction(factory) as session:
            session.get_one(ReviewRun, run_id).github_check_run_id = None

    assert publisher.close_check(run_id) is True

    assert github.history == ["in_progress", conclusion]
    assert github.checks[0]["output"]["title"] == title


def test_closing_without_a_check_does_nothing(
    factory: sessionmaker[Session], run_id: int, github: FakeGitHub, publisher: CheckPublisher
) -> None:
    end_run(factory, "cancelled")

    assert publisher.close_check(run_id) is False
    assert github.history == []


@pytest.mark.parametrize("reason", ["active", "not_allowed", "uninstalled", "removed", "gone"])
def test_some_checks_are_left_alone(
    factory: sessionmaker[Session],
    run_id: int,
    github: FakeGitHub,
    publisher: CheckPublisher,
    client: GitHubAppClient,
    reason: str,
) -> None:
    publisher.open_check(run_id)
    if reason != "active":
        end_run(factory, "cancelled")
    if reason == "not_allowed":
        publisher = CheckPublisher(factory, client, RunTargets(factory, set()))
    github.gone = reason == "gone"
    with transaction(factory) as session:
        repository = session.scalars(select(PullRequest)).one().repository
        if reason == "uninstalled":
            repository.installation.deleted_at = func.now()
        if reason == "removed":
            repository.removed_at = func.now()

    assert publisher.close_check(run_id) is False
    assert github.history == ["in_progress"]


def test_a_check_created_while_its_run_ends_is_still_closed(
    factory: sessionmaker[Session], run_id: int, github: FakeGitHub, publisher: CheckPublisher
) -> None:
    def superseded_meanwhile() -> None:
        end_run(factory, "superseded")
        assert publisher.close_check(run_id) is False  # too early: nothing to close yet

    github.before_create = superseded_meanwhile

    result = execute_run(factory, run_id, "w", stages=stages_of(publisher))

    assert result is ExecutionResult.LEASE_LOST
    assert close_requests(factory) == [run_id]
    assert publisher.close_check(run_id) is True
    assert github.history == ["in_progress", "cancelled"]


def test_the_allowlist_ignores_the_case_of_repository_names(
    factory: sessionmaker[Session], run_id: int
) -> None:
    with transaction(factory) as session:
        session.scalars(select(PullRequest)).one().repository.full_name = "A/W"

    assert RunTargets(factory, {"a/w"}).load_allowed(run_id).repository == "A/W"


def test_the_worker_uses_github_only_with_a_configured_app(
    github_settings: GitHubSettingsFactory,
) -> None:
    without_app = Settings(_env_file=None, database_url="postgresql://u:p@h/db")

    assert create_github_client(without_app) is None
    assert create_github_client(github_settings()) is not None
