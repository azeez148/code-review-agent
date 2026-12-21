"""Typed application settings, loaded once from the environment.

Responsibility:
    Define the process-level configuration schema (the "system" tier of the
    configuration hierarchy in ADR-0016), validate it at startup, and normalise
    host-specific values so the rest of the code never sees them.

Owns:
    ``Settings``, its validators, and the cached ``get_settings`` accessor.

Does not own:
    Organisation or repository review configuration (``.ai-review.yml``),
    which lives in the ``config`` module from Phase 4. Secret storage itself:
    values arrive through environment variables or a secret manager.

Boundaries:
    This is the only module that reads the environment for application
    configuration. Other modules receive a ``Settings`` instance, which keeps
    them testable and keeps hosting details out of business logic (ADR-0020).
"""

import re
from decimal import Decimal
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal, Self

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import Field, SecretStr, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]

_SQLALCHEMY_PREFIX = "postgresql+psycopg://"
_PLAIN_PREFIXES = ("postgres://", "postgresql://")

MIN_WEBHOOK_SECRET_LENGTH = 32
MIN_RSA_KEY_BITS = 2048
_REPOSITORY_NAME = re.compile(r"[a-z0-9-]+/[a-z0-9._-]+")


def _check_rsa_private_key(pem: str) -> None:
    """Raise ``ValueError`` unless ``pem`` is an unencrypted RSA private key of >= 2048 bits.

    Error messages never include the key material, and the original exception is
    suppressed (``from None``) so no library message can carry it either.
    """
    try:
        key = serialization.load_pem_private_key(pem.encode(), password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        msg = "GitHub App private key is not a valid, unencrypted PEM private key"
        raise ValueError(msg) from None
    if not isinstance(key, rsa.RSAPrivateKey):
        msg = "GitHub App private key must be an RSA key"
        raise ValueError(msg)
    if key.key_size < MIN_RSA_KEY_BITS:
        msg = f"GitHub App private key must be at least {MIN_RSA_KEY_BITS} bits"
        raise ValueError(msg)


class Environment(StrEnum):
    """Deployment environment the process is running in."""

    DEVELOPMENT = "development"
    TEST = "test"
    STAGING = "staging"
    PRODUCTION = "production"


class LogFormat(StrEnum):
    """Log output format: JSON for machines, console for humans in development."""

    JSON = "json"
    CONSOLE = "console"


class Settings(BaseSettings):
    """Process configuration, validated when the process starts.

    Values come from environment variables (case-insensitive field names, so
    ``database_url`` reads ``DATABASE_URL``) and, for local development only,
    from a ``.env`` file. Instances are immutable, so configuration cannot drift
    while the process runs.

    Validation errors never echo input values (``hide_input_in_errors``),
    because a malformed ``DATABASE_URL`` would otherwise leak its password into
    logs or tracebacks.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
    )

    app_env: Environment = Environment.DEVELOPMENT
    log_level: LogLevel = "INFO"
    log_format: LogFormat = LogFormat.JSON
    database_url: SecretStr = Field(
        description="PostgreSQL connection URL. Normalised to the psycopg driver form.",
    )

    # Deny by default: only these repositories ("owner/name", comma-separated) are
    # reviewed, whatever the App is installed on. Stored in lower case.
    review_repositories: Annotated[frozenset[str], NoDecode] = frozenset()

    # Needed by the relay and worker only: the API writes to the outbox, so a broker
    # outage cannot stop it accepting webhooks (ADR-0005).
    rabbitmq_url: SecretStr | None = None

    # GitHub App (ADR-0007). All-or-nothing: optional in development and test (CI and
    # the Compose smoke test run without GitHub), required in staging and production.
    github_app_id: int | None = Field(default=None, gt=0)
    github_app_client_id: str | None = Field(
        default=None,
        pattern=r"^Iv[0-9A-Za-z._-]{4,64}$",
        description=(
            "Optional. GitHub recommends the client ID as the JWT issuer (verified "
            "2026-12-03); falls back to the App ID when unset. Not a secret."
        ),
    )
    github_app_slug: str | None = Field(
        default=None,
        pattern=r"^[a-z0-9][a-z0-9-]{0,33}$",
        description="The App's URL name; its bot account is '<slug>[bot]'.",
    )
    github_webhook_secret: SecretStr | None = None
    github_app_private_key: SecretStr | None = Field(
        default=None,
        description="PEM text. Literal '\\n' sequences are accepted for one-line env vars.",
    )
    github_app_private_key_file: Path | None = Field(
        default=None,
        description="Path to the PEM file; preferred on servers (file mount or Docker secret).",
    )

    # AI review is off without a key. The names are deliberately not ANTHROPIC_API_KEY and
    # GEMINI_API_KEY: a key that a developer's shell holds for another tool must not switch
    # on paid calls here. The model decides which key is used, never the other way round.
    ai_review_anthropic_api_key: SecretStr | None = None
    ai_review_gemini_api_key: SecretStr | None = None
    ai_review_model: str = Field(
        default="claude-opus-5-5",
        description="A selectable model from llm/registry.py; checked when the worker starts.",
    )
    ai_review_effort: Literal["low", "medium", "high"] = Field(
        default="medium",
        description="How much the model may think: more finds more, costs more, takes longer.",
    )

    # Our own limits in US dollars (D28). Set one at the provider too: ours can't protect
    # against a bug in our own accounting.
    ai_review_run_limit_usd: Decimal = Field(default=Decimal("1.50"), gt=0, le=1000)
    ai_review_month_limit_usd: Decimal = Field(
        default=Decimal(20),
        gt=0,
        le=1000,
        description="For all repositories together, per calendar month (UTC).",
    )

    @field_validator("log_level", mode="before")
    @classmethod
    def _uppercase_log_level(cls, value: object) -> object:
        """Accept ``info`` as well as ``INFO``; the Literal check runs afterwards."""
        return value.upper() if isinstance(value, str) else value

    @field_validator("database_url", mode="after")
    @classmethod
    def _normalise_database_url(cls, value: SecretStr) -> SecretStr:
        """Rewrite any PostgreSQL URL form to the one SQLAlchemy + psycopg expects.

        Hosts disagree on the scheme (Render and Heroku use ``postgres://``), and
        SQLAlchemy needs the driver named explicitly. Doing this here keeps every
        host-specific quirk in one place. The error message deliberately omits the
        value, which contains credentials.
        """
        raw = value.get_secret_value().strip()
        if raw.startswith(_SQLALCHEMY_PREFIX):
            return SecretStr(raw)
        for prefix in _PLAIN_PREFIXES:
            if raw.startswith(prefix):
                return SecretStr(_SQLALCHEMY_PREFIX + raw.removeprefix(prefix))
        msg = (
            "DATABASE_URL must be a PostgreSQL URL starting with postgres://, "
            "postgresql:// or postgresql+psycopg://"
        )
        raise ValueError(msg)

    @field_validator("review_repositories", mode="before")
    @classmethod
    def _split_repositories(cls, value: object) -> object:
        """Parse the comma-separated list; a malformed name stops startup."""
        if not isinstance(value, str):
            return value
        names = frozenset(name.strip().lower() for name in value.split(",") if name.strip())
        if not all(_REPOSITORY_NAME.fullmatch(name) for name in names):
            msg = "REVIEW_REPOSITORIES must be a comma-separated list of owner/name"
            raise ValueError(msg)
        return names

    @field_validator("rabbitmq_url", mode="after")
    @classmethod
    def _check_rabbitmq_url(cls, value: SecretStr | None) -> SecretStr | None:
        """Reject non-AMQP URLs at startup; the message omits the value (credentials)."""
        if value is not None and not value.get_secret_value().startswith(("amqp://", "amqps://")):
            msg = "RABBITMQ_URL must start with amqp:// or amqps://"
            raise ValueError(msg)
        return value

    @field_validator("ai_review_anthropic_api_key", "ai_review_gemini_api_key", mode="after")
    @classmethod
    def _check_ai_key(cls, value: SecretStr | None, info: ValidationInfo) -> SecretStr | None:
        """Treat an empty value as "off", and reject a key that was pasted incorrectly.

        The message omits the value.
        """
        if value is None or not value.get_secret_value():
            return None
        key = value.get_secret_value()
        if not (key.isascii() and key.isprintable()) or " " in key:
            name = str(info.field_name).upper()
            msg = f"{name} must not contain spaces or special characters"
            raise ValueError(msg)
        return value

    @model_validator(mode="after")
    def _validate_github_app(self) -> Self:
        """Enforce all-or-nothing GitHub settings, required outside development and test.

        A half-configured App (an ID but no key) would only fail at the first webhook;
        failing here, at startup, is cheaper and clearer. The key is parsed now, so a
        corrupt, encrypted or weak key is caught before the process serves traffic.
        """
        if self.github_app_private_key and self.github_app_private_key_file:
            msg = "Set GITHUB_APP_PRIVATE_KEY or GITHUB_APP_PRIVATE_KEY_FILE, not both"
            raise ValueError(msg)

        present = {
            "GITHUB_APP_ID": self.github_app_id is not None,
            "GITHUB_APP_SLUG": self.github_app_slug is not None,
            "GITHUB_WEBHOOK_SECRET": self.github_webhook_secret is not None,
            "GITHUB_APP_PRIVATE_KEY or GITHUB_APP_PRIVATE_KEY_FILE": (
                self.github_app_private_key is not None
                or self.github_app_private_key_file is not None
            ),
        }
        if not any(present.values()):
            if self.app_env in (Environment.STAGING, Environment.PRODUCTION):
                msg = f"GitHub App settings are required in {self.app_env.value}"
                raise ValueError(msg)
            return self

        missing = [name for name, is_set in present.items() if not is_set]
        if missing:
            msg = f"Incomplete GitHub App settings; missing: {', '.join(missing)}"
            raise ValueError(msg)

        secret = self.github_webhook_secret
        if secret is not None and len(secret.get_secret_value()) < MIN_WEBHOOK_SECRET_LENGTH:
            msg = f"GITHUB_WEBHOOK_SECRET must be at least {MIN_WEBHOOK_SECRET_LENGTH} characters"
            raise ValueError(msg)

        _check_rsa_private_key(self.github_app_private_key_pem().get_secret_value())
        return self

    @property
    def github_app_configured(self) -> bool:
        """Whether the GitHub App is configured (validation guarantees all-or-nothing)."""
        return self.github_app_id is not None

    @property
    def github_jwt_issuer(self) -> str | None:
        """The App JWT ``iss`` claim: the client ID if set (recommended), else the App ID."""
        if self.github_app_client_id is not None:
            return self.github_app_client_id
        return str(self.github_app_id) if self.github_app_id is not None else None

    @property
    def github_bot_login(self) -> str | None:
        """The App's bot login, e.g. ``review-agent-dev[bot]``, used to ignore our own events."""
        return f"{self.github_app_slug}[bot]" if self.github_app_slug else None

    def github_app_private_key_pem(self) -> SecretStr:
        """Return the App's private key PEM, from the inline value or the key file.

        Raises:
            ValueError: if the App is not configured or the key file cannot be read.
                The message names the file path but never its content.
        """
        if self.github_app_private_key is not None:
            pem = self.github_app_private_key.get_secret_value().replace("\\n", "\n")
            return SecretStr(pem.strip() + "\n")
        if self.github_app_private_key_file is not None:
            path = self.github_app_private_key_file
            try:
                return SecretStr(path.read_text(encoding="utf-8"))
            except OSError:
                msg = f"Cannot read GITHUB_APP_PRIVATE_KEY_FILE at {path}"
                raise ValueError(msg) from None
        msg = "GitHub App private key is not configured"
        raise ValueError(msg)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings, reading the environment on first call only.

    Raises:
        pydantic.ValidationError: if required values are missing or invalid. Callers
            at startup should let this propagate so the process fails fast.
    """
    return Settings()
