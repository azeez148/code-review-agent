"""Integration tests: from a queued run to the check's text, with GitHub faked by respx."""

import json
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from review_agent.db.engine import transaction
from review_agent.github.client import GitHubAppClient
from review_agent.runs.models import ReviewStage
from review_agent.runs.pipeline import ExecutionResult, Stage, StageFailedError, execute_run
from review_agent.runs.preparation import MAX_FILE_BYTES, Preparation
from review_agent.runs.publisher import CheckPublisher
from review_agent.runs.target import RunTargets
from review_agent.runs.worker import create_review_stages
from tests.integration.fake_repository import FakeRepository

pytestmark = pytest.mark.integration

SECRET = "gh" + "p_" + "a1" * 18


def new_stages(factory: sessionmaker[Session], client: GitHubAppClient) -> tuple[Stage, ...]:
    """The worker's own stages, for one execution."""
    targets = RunTargets(factory, {"a/w"})
    publisher = CheckPublisher(factory, client, targets)
    return create_review_stages(factory, targets, client, publisher, reviewer=None)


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
    assert repository.output["title"] == "Not reviewed: AI review is not set up"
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

    assert repository.output["title"] == "Not reviewed: reviews are switched off"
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
