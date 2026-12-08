"""Unit tests for the GitHub App settings: all-or-nothing, environment rules, key checks."""

from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from pydantic import ValidationError

from review_agent.settings import Environment, Settings

_ENV_VARS = (
    "APP_ENV",
    "DATABASE_URL",
    "GITHUB_APP_ID",
    "GITHUB_APP_SLUG",
    "GITHUB_WEBHOOK_SECRET",
    "GITHUB_APP_PRIVATE_KEY",
    "GITHUB_APP_PRIVATE_KEY_FILE",
)
WEBHOOK_SECRET = "s" * 64


def _pem(key: rsa.RSAPrivateKey | ec.EllipticCurvePrivateKey) -> str:
    # TraditionalOpenSSL ("BEGIN RSA PRIVATE KEY") is the format GitHub downloads.
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode()


@pytest.fixture(scope="module")
def rsa_pem() -> str:
    return _pem(rsa.generate_private_key(public_exponent=65537, key_size=2048))


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {"database_url": "postgresql://u:p@localhost/db"}
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def github_values(rsa_pem: str, **overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "github_app_id": 123456,
        "github_app_slug": "review-agent-dev",
        "github_webhook_secret": WEBHOOK_SECRET,
        "github_app_private_key": rsa_pem,
    }
    values.update(overrides)
    return values


def test_github_settings_are_optional_in_development_and_test() -> None:
    for env in (Environment.DEVELOPMENT, Environment.TEST):
        settings = make_settings(app_env=env)

        assert settings.github_app_configured is False
        assert settings.github_bot_login is None


@pytest.mark.parametrize("env", [Environment.STAGING, Environment.PRODUCTION])
def test_github_settings_are_required_in_staging_and_production(env: Environment) -> None:
    with pytest.raises(ValidationError, match="GitHub App settings are required"):
        make_settings(app_env=env)


def test_complete_settings_with_inline_key_are_accepted(rsa_pem: str) -> None:
    settings = make_settings(app_env=Environment.PRODUCTION, **github_values(rsa_pem))

    assert settings.github_app_configured is True
    assert settings.github_bot_login == "review-agent-dev[bot]"
    assert "BEGIN RSA PRIVATE KEY" in settings.github_app_private_key_pem().get_secret_value()


def test_inline_key_with_escaped_newlines_is_accepted(rsa_pem: str) -> None:
    one_line = rsa_pem.strip().replace("\n", "\\n")  # how a key looks in a single-line env var

    settings = make_settings(**github_values(rsa_pem, github_app_private_key=one_line))

    assert settings.github_app_private_key_pem().get_secret_value() == rsa_pem


def test_key_can_be_read_from_a_file(rsa_pem: str, tmp_path: Path) -> None:
    key_file = tmp_path / "app.pem"
    key_file.write_text(rsa_pem, encoding="utf-8")

    settings = make_settings(
        **github_values(rsa_pem, github_app_private_key=None, github_app_private_key_file=key_file)
    )

    assert settings.github_app_private_key_pem().get_secret_value() == rsa_pem


def test_missing_key_file_fails_and_names_the_path_only(rsa_pem: str, tmp_path: Path) -> None:
    missing = tmp_path / "absent.pem"

    with pytest.raises(ValidationError, match="Cannot read GITHUB_APP_PRIVATE_KEY_FILE"):
        make_settings(
            **github_values(
                rsa_pem, github_app_private_key=None, github_app_private_key_file=missing
            )
        )


def test_inline_key_and_key_file_together_are_rejected(rsa_pem: str, tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="not both"):
        make_settings(**github_values(rsa_pem, github_app_private_key_file=tmp_path / "k.pem"))


def test_partial_settings_name_what_is_missing() -> None:
    with pytest.raises(ValidationError) as excinfo:
        make_settings(github_app_id=123456)

    message = str(excinfo.value)
    assert "GITHUB_APP_SLUG" in message
    assert "GITHUB_WEBHOOK_SECRET" in message
    assert "GITHUB_APP_PRIVATE_KEY" in message


def test_short_webhook_secret_is_rejected_without_echo(rsa_pem: str) -> None:
    with pytest.raises(ValidationError) as excinfo:
        make_settings(**github_values(rsa_pem, github_webhook_secret="too-short-secret"))

    assert "at least 32 characters" in str(excinfo.value)
    assert "too-short-secret" not in str(excinfo.value)


def test_malformed_key_is_rejected_without_echo(rsa_pem: str) -> None:
    garbage = "-----BEGIN RSA PRIVATE KEY-----\nNOTREALLYAKEY123\n-----END RSA PRIVATE KEY-----"

    with pytest.raises(ValidationError) as excinfo:
        make_settings(**github_values(rsa_pem, github_app_private_key=garbage))

    assert "not a valid, unencrypted PEM private key" in str(excinfo.value)
    assert "NOTREALLYAKEY123" not in str(excinfo.value)


def test_non_rsa_key_is_rejected(rsa_pem: str) -> None:
    ec_pem = _pem(ec.generate_private_key(ec.SECP256R1()))

    with pytest.raises(ValidationError, match="must be an RSA key"):
        make_settings(**github_values(rsa_pem, github_app_private_key=ec_pem))


def test_weak_rsa_key_is_rejected(rsa_pem: str) -> None:
    # Deliberately weak: this test proves such keys are rejected.
    weak_pem = _pem(rsa.generate_private_key(public_exponent=65537, key_size=1024))  # noqa: S505

    with pytest.raises(ValidationError, match="at least 2048 bits"):
        make_settings(**github_values(rsa_pem, github_app_private_key=weak_pem))


def test_key_and_secret_never_appear_in_repr(rsa_pem: str) -> None:
    settings = make_settings(**github_values(rsa_pem))

    text = repr(settings) + str(settings)
    assert "PRIVATE KEY" not in text
    assert WEBHOOK_SECRET not in text


@pytest.mark.parametrize("slug", ["Review-Agent", "review_agent", "-starts-with-dash", "x" * 35])
def test_invalid_app_slug_is_rejected(rsa_pem: str, slug: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(**github_values(rsa_pem, github_app_slug=slug))


def test_values_are_read_from_environment_variables(
    rsa_pem: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_file = tmp_path / "app.pem"
    key_file.write_text(rsa_pem, encoding="utf-8")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost/db")
    monkeypatch.setenv("GITHUB_APP_ID", "123456")
    monkeypatch.setenv("GITHUB_APP_SLUG", "review-agent-dev")
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY_FILE", str(key_file))

    settings = Settings(_env_file=None)

    assert settings.github_app_id == 123456
    assert settings.github_app_configured is True
