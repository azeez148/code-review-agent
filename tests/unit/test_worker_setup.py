"""Unit tests for how a worker process is put together. Nothing is connected."""

from collections.abc import Callable, Iterator, Sequence
from typing import Any

import dramatiq
import pytest

from review_agent.runs import worker
from review_agent.runs.broker import CLOSE_CHECK_ACTOR, EXECUTE_RUN_ACTOR
from review_agent.runs.pipeline import STAGE_NAMES, STAGES, Stage, create_stages
from review_agent.runs.preparation import Preparation
from tests.conftest import GitHubSettingsFactory


@pytest.fixture(autouse=True)
def _restore_broker() -> Iterator[None]:
    before = dramatiq.get_broker()
    yield
    dramatiq.set_broker(before)


def test_a_configured_worker_gives_each_execution_its_own_workspace(
    github_settings: GitHubSettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    factories: list[Callable[[], Sequence[Stage]]] = []
    declare = worker.declare_actor

    def spy(*args: Any, new_stages: Callable[[], Sequence[Stage]]) -> Any:
        factories.append(new_stages)
        return declare(*args, new_stages=new_stages)

    settings = github_settings(rabbitmq_url="amqp://u:p@127.0.0.1:1/")
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "configure_logging", lambda _settings: None)
    monkeypatch.setattr(worker, "declare_actor", spy)

    worker.setup_worker()

    assert dramatiq.get_broker().get_declared_actors() >= {EXECUTE_RUN_ACTOR, CLOSE_CHECK_ACTOR}
    (new_stages,) = factories
    first, second = new_stages(), new_stages()
    assert [stage.name for stage in first] == list(STAGE_NAMES)
    placeholder = STAGES[0].execute
    assert [stage.name for stage in first if stage.execute is placeholder] == [
        "primary_review",
        "finalize_findings",
        "evaluate_policy",
    ]
    owners = [getattr(stage.execute, "__self__", None) for stage in (*first, *second)]
    assert len({id(owner) for owner in owners if isinstance(owner, Preparation)}) == 2


def test_misspelled_stages_are_refused() -> None:
    with pytest.raises(ValueError, match="publsh"):
        create_stages({"publsh": STAGES[0].execute})
