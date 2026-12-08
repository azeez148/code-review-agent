"""Unit tests for broker configuration and the outbox message contract."""

import pytest
from pydantic import ValidationError

from review_agent.runs.broker import UnknownTopicError, create_broker, to_message
from review_agent.settings import Settings

DB = "postgresql://u:p@h/db"


def test_broker_requires_a_configured_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RABBITMQ_URL", raising=False)

    with pytest.raises(ValueError, match="RABBITMQ_URL is required"):
        create_broker(Settings(_env_file=None, database_url=DB))


def test_broker_uses_confirms_and_short_timeouts() -> None:
    settings = Settings(_env_file=None, database_url=DB, rabbitmq_url="amqp://u:p@a/;amqp://u:p@b/")

    broker = create_broker(settings)

    assert broker.confirm_delivery is True
    assert [p.host for p in broker.parameters] == ["a", "b"]
    assert {p.socket_timeout for p in broker.parameters} == {5}
    assert {p.blocked_connection_timeout for p in broker.parameters} == {10}


def test_non_amqp_url_is_rejected_without_echo() -> None:
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None, database_url=DB, rabbitmq_url="http://u:hunter2@h")

    assert "RABBITMQ_URL must start with" in str(excinfo.value)
    assert "hunter2" not in str(excinfo.value)


def test_unknown_topics_are_rejected() -> None:
    with pytest.raises(UnknownTopicError):
        to_message("nonsense", {})
