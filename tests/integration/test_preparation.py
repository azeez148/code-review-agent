"""Integration tests: from a queued run to the check's text, with GitHub faked by respx."""

import base64
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from review_agent.db.engine import transaction
from review_agent.github.client import API_BASE_URL, RAW_CONTENT, GitHubAppClient
from review_agent.runs.models import ReviewRun, ReviewStage
from review_agent.runs.pipeline import ExecutionResult, Stage, StageFailedError, execute_run
from review_agent.runs.preparation import MAX_FILE_BYTES, Preparation
from review_agent.runs.publisher import CheckPublisher
from review_agent.runs.target import RunTargets
from review_agent.runs.worker import create_review_stages

pytestmark = pytest.mark.integration

HEAD = "b" * 40
CONFIG_URL = "/repos/a/w/contents/.ai-review.yml"
SECRET = "gh" + "p_" + "a1" * 18


class FakeRepository:
    """A repository with a base commit, a pull request, and one check."""

    def __init__(self, router: respx.MockRouter, base_sha: str) -> None:
        """Register the routes; tests change the attributes to change the answers."""
        self.settings: bytes | None = None  # in the base commit
        self.files: dict[str, bytes] = {"src/a.py": b"x = 1\n"}  # added by the PR
        self.output: dict[str, str] = {}
        self.reads: list[str] = []
        self.fail_next_publish = False
        self.base_sha = base_sha
        expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        router.post("/app/installations/77/access_tokens").respond(
            201, json={"token": "t", "expires_at": expires}
        )
        router.get("/repos/a/w/pulls/1").respond(
            json={"state": "open", "head": {"sha": HEAD}, "updated_at": "2100-01-01T00:00:00Z"}
        )
        router.get(f"/repos/a/w/commits/{HEAD}/check-runs").respond(json={"check_runs": []})
        router.post("/repos/a/w/check-runs").respond(201, json={"id": 5})
        router.patch("/repos/a/w/check-runs/5").mock(side_effect=self._publish)
        router.get(CONFIG_URL).mock(side_effect=self._settings)
        router.get(f"/repos/a/w/compare/{base_sha}...{HEAD}").mock(side_effect=self._compare)
        router.get(url__regex=r".*/git/blobs/(?P<sha>\w+)$").mock(side_effect=self._blob)

    def _settings(self, request: httpx.Request) -> httpx.Response:
        self.reads.append("settings")
        # Only the base commit has the file these tests expect; the head must not be asked.
        assert request.url.params["ref"] == self.base_sha
        if self.settings is None:
            return httpx.Response(404)
        return httpx.Response(200, content=self.settings, headers={"content-type": RAW_CONTENT})

    def _compare(self, _request: httpx.Request) -> httpx.Response:
        self.reads.append("compare")
        files = []
        for path, content in self.files.items():
            lines = content.decode().splitlines()
            patch = "\n".join([f"@@ -0,0 +1,{len(lines)} @@", *(f"+{line}" for line in lines)])
            sha = base64.b16encode(path.encode()).decode()
            files.append({"filename": path, "status": "added", "sha": sha, "patch": patch})
        return httpx.Response(200, json={"files": files})

    def _blob(self, _request: httpx.Request, sha: str) -> httpx.Response:
        path = base64.b16decode(sha).decode()
        self.reads.append(path)
        if "submodule" in path:
            return httpx.Response(404)
        return httpx.Response(200, content=self.files[path], headers={"content-type": RAW_CONTENT})

    def _publish(self, request: httpx.Request) -> httpx.Response:
        if self.fail_next_publish:
            self.fail_next_publish = False
            return httpx.Response(422)
        body = json.loads(request.content)
        assert body["conclusion"] == "neutral"
        self.output = body["output"]
        return httpx.Response(200, json={})


@pytest.fixture
def repository(factory: sessionmaker[Session], run_id: int) -> Iterator[FakeRepository]:
    with transaction(factory) as session:
        base_sha = session.get_one(ReviewRun, run_id).base_sha
    with respx.mock(base_url=API_BASE_URL, assert_all_called=False) as router:
        yield FakeRepository(router, base_sha)


@pytest.fixture
def client(rsa_private_key_pem: str) -> Iterator[GitHubAppClient]:
    with GitHubAppClient(issuer="4242", private_key_pem=SecretStr(rsa_private_key_pem)) as client:
        yield client


def new_stages(factory: sessionmaker[Session], client: GitHubAppClient) -> tuple[Stage, ...]:
    """The worker's own stages, for one execution."""
    targets = RunTargets(factory, {"a/w"})
    return create_review_stages(targets, client, CheckPublisher(factory, client, targets))


def summaries(factory: sessionmaker[Session]) -> dict[str, dict[str, Any] | None]:
    with transaction(factory) as session:
        return {row.name: row.summary for row in session.scalars(select(ReviewStage))}


def test_the_check_shows_what_would_be_reviewed(
    factory: sessionmaker[Session],
    run_id: int,
    repository: FakeRepository,
    client: GitHubAppClient,
) -> None:
    repository.settings = b"version: 1\nignore: [docs/]\n"
    repository.files |= {
        "docs/conf.py": b"y = 2\n",
        "src/key.py": f"KEY = '{SECRET}'\n".encode(),
        "big.py": b"z" * (MAX_FILE_BYTES + 1),
        "submodule.py": b"Subproject commit 0\n",
    }

    result = execute_run(factory, run_id, "w", stages=new_stages(factory, client))

    assert result is ExecutionResult.COMPLETED
    text = repository.output["summary"]
    assert repository.output["title"] == "No AI review yet: 2 files ready, 3 left out"
    assert "`src/a.py`: 1 changed line, whole file" in text
    assert "`docs/conf.py`: ignored by the repository's settings" in text
    assert "`big.py`: **not covered**: the file is too large" in text
    assert "`submodule.py`: **not covered**: GitHub has no content" in text
    assert "docs/conf.py" not in repository.reads
    assert SECRET not in json.dumps(repository.output)
    stored = summaries(factory)
    assert stored["resolve_config"] == {"source": "file", "enabled": True}
    assert stored["compute_scope"] == {
        "files": 4,
        "changed_lines": 4,
        "skipped_files": {"ignored": 1},
        "truncated": False,
    }
    context = stored["build_context"] or {}
    assert context["dropped_files"] == {"too_large": 1, "missing": 1}
    assert (context["files"], context["redacted_lines"]) == (2, 1)
    assert "src/" not in json.dumps(stored)  # neither code nor names are stored


def test_a_pull_request_cannot_change_its_own_settings(
    factory: sessionmaker[Session],
    run_id: int,
    repository: FakeRepository,
    client: GitHubAppClient,
) -> None:
    repository.files[".ai-review.yml"] = b"version: 1\nenabled: false\n"

    execute_run(factory, run_id, "w", stages=new_stages(factory, client))

    assert "`src/a.py`: 1 changed line" in repository.output["summary"]
    assert "does not affect its own review" in repository.output["summary"]


def test_a_repository_can_switch_reviews_off(
    factory: sessionmaker[Session],
    run_id: int,
    repository: FakeRepository,
    client: GitHubAppClient,
) -> None:
    repository.settings = b"version: 1\nenabled: false\n"

    execute_run(factory, run_id, "w", stages=new_stages(factory, client))

    assert repository.output["title"] == "Reviews are switched off"
    assert "src/a.py" not in repository.reads
    assert summaries(factory)["build_context"] == {"skipped": "disabled"}


@pytest.mark.parametrize("settings", [b"version: 1\nenabeld: false\n", b"#" * 20_000])
def test_invalid_settings_mean_the_defaults(
    factory: sessionmaker[Session],
    run_id: int,
    repository: FakeRepository,
    client: GitHubAppClient,
    settings: bytes,
) -> None:
    repository.settings = settings

    execute_run(factory, run_id, "w", stages=new_stages(factory, client))

    assert "is invalid, so the default settings were used" in repository.output["summary"]
    assert "`src/a.py`" in repository.output["summary"]
    assert summaries(factory)["resolve_config"] == {"source": "invalid", "enabled": True}


def test_a_resumed_run_works_out_the_same_result_again(
    factory: sessionmaker[Session],
    run_id: int,
    repository: FakeRepository,
    client: GitHubAppClient,
) -> None:
    repository.fail_next_publish = True
    with pytest.raises(StageFailedError, match="publish"):
        execute_run(factory, run_id, "w1", stages=new_stages(factory, client))
    once = ["settings", "compare", "src/a.py"]
    assert repository.reads == once  # each thing is read once per execution

    result = execute_run(factory, run_id, "w2", stages=new_stages(factory, client))

    assert result is ExecutionResult.COMPLETED
    assert repository.reads == once * 2
    assert "`src/a.py`: 1 changed line" in repository.output["summary"]


def test_a_workspace_belongs_to_one_run(
    factory: sessionmaker[Session],
    run_id: int,
    repository: FakeRepository,
    client: GitHubAppClient,
) -> None:
    preparation = Preparation(RunTargets(factory, {"a/w"}), client)
    preparation.resolve_config(run_id)

    with pytest.raises(ValueError, match="one run"):
        preparation.compute_scope(run_id + 1)
