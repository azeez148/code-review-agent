"""Unit tests for how a worker process is put together. Nothing is connected."""

from collections.abc import Callable, Iterator, Sequence
from typing import Any

import dramatiq
import pytest
from pydantic import SecretStr
from sqlalchemy.orm import Session, sessionmaker

from review_agent.llm.anthropic import AnthropicClient
from review_agent.llm.gemini import GeminiClient
from review_agent.llm.registry import UnknownModelError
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
        "evaluate_policy",
    ]
    owners = [getattr(stage.execute, "__self__", None) for stage in (*first, *second)]
    assert len({id(owner) for owner in owners if isinstance(owner, Preparation)}) == 2


def test_misspelled_stages_are_refused() -> None:
    with pytest.raises(ValueError, match="publsh"):
        create_stages({"publsh": STAGES[0].execute})


KEY = "sk-ant-" + "test"
GEMINI_KEY = "AQ." + "test"
NO_DATABASE = sessionmaker[Session]()  # never used: creating a reviewer connects to nothing


def test_without_a_key_there_is_no_reviewer(github_settings: GitHubSettingsFactory) -> None:
    assert worker.create_reviewer(github_settings(), NO_DATABASE) is None


def test_the_reviewer_follows_the_settings(github_settings: GitHubSettingsFactory) -> None:
    settings = github_settings(
        ai_review_anthropic_api_key=KEY, ai_review_model="claude-sonnet-5-5", ai_review_effort="low"
    )

    reviewer = worker.create_reviewer(settings, NO_DATABASE)

    assert reviewer is not None
    assert (reviewer.model, reviewer.effort) == ("claude-sonnet-5-5", "low")
    assert KEY not in repr(reviewer)


@pytest.mark.parametrize(
    ("model", "adapter", "public_code_only"),
    [
        ("claude-opus-5-5", AnthropicClient, False),
        ("gemini-4-hydrogen", GeminiClient, True),
    ],
)
def test_the_model_decides_who_receives_the_code(
    github_settings: GitHubSettingsFactory,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    adapter: type,
    public_code_only: bool,
) -> None:
    used: list[tuple[type, str]] = []

    def spy(wanted: type) -> Callable[[SecretStr], Any]:
        def create(key: SecretStr) -> Any:
            used.append((wanted, key.get_secret_value()))
            return wanted(key)

        return create

    for provider, wanted in list(worker._ADAPTERS.items()):
        monkeypatch.setitem(worker._ADAPTERS, provider, spy(wanted))  # type: ignore[arg-type]
    settings = github_settings(
        ai_review_anthropic_api_key=KEY, ai_review_gemini_api_key=GEMINI_KEY, ai_review_model=model
    )

    reviewer = worker.create_reviewer(settings, NO_DATABASE)

    assert reviewer is not None
    assert (reviewer.model, reviewer.public_code_only) == (model, public_code_only)
    assert used == [(adapter, KEY if adapter is AnthropicClient else GEMINI_KEY)]


@pytest.mark.parametrize(
    ("model", "keys", "missing"),
    [
        (
            "gemini-4-hydrogen",
            {"ai_review_anthropic_api_key": KEY},
            "AI_REVIEW_GEMINI_API_KEY",
        ),
        (
            "claude-opus-5-5",
            {"ai_review_gemini_api_key": GEMINI_KEY},
            "AI_REVIEW_ANTHROPIC_API_KEY",
        ),
    ],
)
def test_a_key_for_the_wrong_provider_stops_the_worker(
    github_settings: GitHubSettingsFactory, model: str, keys: dict[str, str], missing: str
) -> None:
    settings = github_settings(ai_review_model=model, **keys)

    with pytest.raises(worker.MissingApiKeyError, match=missing) as excinfo:
        worker.create_reviewer(settings, NO_DATABASE)

    assert not any(key in str(excinfo.value) for key in keys.values())


def test_an_unknown_model_stops_the_worker(github_settings: GitHubSettingsFactory) -> None:
    settings = github_settings(ai_review_anthropic_api_key=KEY, ai_review_model="claude-opsu-5-5")

    with pytest.raises(UnknownModelError, match="choose one of"):
        worker.create_reviewer(settings, NO_DATABASE)
