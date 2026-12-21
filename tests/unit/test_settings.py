"""Unit tests for review_agent.settings: validation, normalisation and secret hygiene."""

import pytest
from pydantic import ValidationError

from review_agent.settings import Environment, LogFormat, Settings

_ENV_VARS = (
    "APP_ENV",
    "LOG_LEVEL",
    "LOG_FORMAT",
    "DATABASE_URL",
    "REVIEW_REPOSITORIES",
    "GITHUB_APP_ID",
    "GITHUB_APP_SLUG",
    "GITHUB_WEBHOOK_SECRET",
    "GITHUB_APP_PRIVATE_KEY",
    "GITHUB_APP_PRIVATE_KEY_FILE",
    "AI_REVIEW_ANTHROPIC_API_KEY",
    "AI_REVIEW_GEMINI_API_KEY",
    "AI_REVIEW_MODEL",
    "AI_REVIEW_EFFORT",
    "AI_REVIEW_RUN_LIMIT_USD",
    "AI_REVIEW_MONTH_LIMIT_USD",
)


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every test independent of the developer's shell and .env file."""
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {"database_url": "postgresql://user:pw@localhost:5432/db"}
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def test_missing_database_url_fails_fast_and_names_the_field() -> None:
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None)

    assert "database_url" in str(excinfo.value)


@pytest.mark.parametrize(
    "url",
    [
        "postgres://user:pw@host:5432/db",
        "postgresql://user:pw@host:5432/db",
        "postgresql+psycopg://user:pw@host:5432/db",
    ],
)
def test_database_url_is_normalised_to_the_psycopg_driver(url: str) -> None:
    settings = make_settings(database_url=url)

    assert settings.database_url.get_secret_value() == "postgresql+psycopg://user:pw@host:5432/db"


def test_non_postgres_url_is_rejected_without_echoing_the_value() -> None:
    with pytest.raises(ValidationError) as excinfo:
        make_settings(database_url="mysql://user:hunter2@host/db")

    message = str(excinfo.value)
    assert "PostgreSQL URL" in message
    assert "hunter2" not in message


def test_database_url_is_hidden_in_repr_and_str() -> None:
    settings = make_settings(database_url="postgresql://user:hunter2@host/db")

    assert "hunter2" not in repr(settings)
    assert "hunter2" not in str(settings)


def test_values_are_read_from_environment_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@db:5432/app")
    monkeypatch.setenv("APP_ENV", "test")  # production would also require GitHub settings
    monkeypatch.setenv("LOG_LEVEL", "warning")
    monkeypatch.setenv("LOG_FORMAT", "console")

    settings = Settings(_env_file=None)

    assert settings.app_env is Environment.TEST
    assert settings.log_level == "WARNING"
    assert settings.log_format is LogFormat.CONSOLE
    assert settings.database_url.get_secret_value() == "postgresql+psycopg://u:p@db:5432/app"


def test_defaults_are_safe_for_machines() -> None:
    settings = make_settings()

    assert settings.app_env is Environment.DEVELOPMENT
    assert settings.log_level == "INFO"
    assert settings.log_format is LogFormat.JSON


def test_invalid_log_level_is_rejected() -> None:
    with pytest.raises(ValidationError):
        make_settings(log_level="LOUD")


def test_settings_are_immutable() -> None:
    settings = make_settings()

    with pytest.raises(ValidationError):
        settings.log_level = "DEBUG"  # type: ignore[misc]


def test_no_repository_is_reviewed_by_default() -> None:
    assert make_settings().review_repositories == frozenset()


def test_repository_allowlist_is_read_as_a_comma_separated_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("REVIEW_REPOSITORIES", " Acme/Widgets, acme/api.v2 ,")

    assert make_settings().review_repositories == {"acme/widgets", "acme/api.v2"}


@pytest.mark.parametrize("value", ["widgets", "acme/*", "https://github.com/acme/widgets"])
def test_malformed_repository_names_are_rejected(value: str) -> None:
    with pytest.raises(ValidationError, match="comma-separated list of owner/name"):
        make_settings(review_repositories=value)


def test_ai_review_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.setenv(name, "a-key-meant-for-another-tool")

    settings = make_settings()

    assert settings.ai_review_anthropic_api_key is None
    assert settings.ai_review_gemini_api_key is None


AI_KEYS = pytest.mark.parametrize(
    "name", ["ai_review_anthropic_api_key", "ai_review_gemini_api_key"]
)


@AI_KEYS
def test_an_empty_ai_key_means_off(name: str) -> None:
    assert getattr(make_settings(**{name: ""}), name) is None


@AI_KEYS
@pytest.mark.parametrize("key", ["sk-ant-hunter2 ", "sk-ant-\nhunter2", "sk-ant-hunter2\u00e9"])
def test_a_badly_pasted_ai_key_is_rejected_without_echoing_it(name: str, key: str) -> None:
    with pytest.raises(ValidationError) as excinfo:
        make_settings(**{name: key})

    assert f"{name.upper()} must not contain" in str(excinfo.value)
    assert "hunter2" not in str(excinfo.value)


def test_ai_effort_is_limited_to_known_levels() -> None:
    with pytest.raises(ValidationError):
        make_settings(ai_review_effort="max")


@pytest.mark.parametrize("value", ["0", "-1", "NaN", "Infinity", "lots", "5000"])
@pytest.mark.parametrize("name", ["ai_review_run_limit_usd", "ai_review_month_limit_usd"])
def test_a_spending_limit_must_be_a_sensible_amount(name: str, value: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(**{name: value})
