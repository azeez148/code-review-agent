"""Shared fixtures for all tests."""

import logging
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import structlog
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from review_agent.log import clear_request_context
from review_agent.settings import Environment, LogFormat, Settings

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TEST_WEBHOOK_SECRET = "test-webhook-secret-" + "x" * 44
TEST_APP_SLUG = "review-agent-test"
TEST_BOT_LOGIN = f"{TEST_APP_SLUG}[bot]"

GitHubSettingsFactory = Callable[..., Settings]


@pytest.fixture(scope="session")
def rsa_private_key_pem() -> str:
    """A throwaway 2048-bit RSA key in GitHub's download format, generated once per run."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode()


@pytest.fixture
def github_settings(rsa_private_key_pem: str) -> GitHubSettingsFactory:
    """Build ``Settings`` with a complete test GitHub App, for a given database URL."""

    def build(
        database_url: str = "postgresql://u:p@127.0.0.1:1/none", **overrides: object
    ) -> Settings:
        values: dict[str, object] = {
            "database_url": database_url,
            "app_env": Environment.TEST,
            "log_format": LogFormat.JSON,
            "github_app_id": 4242,
            "github_app_slug": TEST_APP_SLUG,
            "github_webhook_secret": TEST_WEBHOOK_SECRET,
            "github_app_private_key": rsa_private_key_pem,
        }
        values.update(overrides)
        return Settings(_env_file=None, **values)  # type: ignore[arg-type]

    return build


@pytest.fixture(autouse=True)
def _reset_logging() -> Iterator[None]:
    """Give each test a clean logging configuration and an empty request context.

    ``configure_logging`` mutates process-global state (root handlers, structlog
    config), so without this one test's configuration would leak into the next.
    """
    clear_request_context()
    yield
    clear_request_context()
    structlog.reset_defaults()
    logging.getLogger().handlers.clear()
