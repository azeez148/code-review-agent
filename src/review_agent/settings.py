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

from enum import StrEnum
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]

_SQLALCHEMY_PREFIX = "postgresql+psycopg://"
_PLAIN_PREFIXES = ("postgres://", "postgresql://")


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


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings, reading the environment on first call only.

    Raises:
        pydantic.ValidationError: if required values are missing or invalid. Callers
            at startup should let this propagate so the process fails fast.
    """
    return Settings()
