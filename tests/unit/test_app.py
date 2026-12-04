"""Tests for the API factory, health endpoints and request-context middleware.

These need no database: the engine connects lazily, and the unreachable URL used
here points at a closed local port, so connection attempts fail immediately.
"""

import json
import logging
import time
from collections.abc import Iterator
from typing import cast

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from review_agent.health import database_is_ready
from review_agent.log import get_logger
from review_agent.main import REQUEST_ID_HEADER, create_app
from review_agent.settings import Environment, LogFormat, Settings

UNREACHABLE_DB = "postgresql://user:pw@127.0.0.1:1/none"


def make_settings(app_env: Environment = Environment.TEST) -> Settings:
    return Settings(
        _env_file=None,
        database_url=UNREACHABLE_DB,
        app_env=app_env,
        log_format=LogFormat.JSON,
    )


@pytest.fixture
def client() -> Iterator[TestClient]:
    app = create_app(make_settings())

    @app.get("/_test/log")
    def emit_log_line() -> dict[str, str]:
        get_logger("test").info("inside_endpoint")
        return {"status": "logged"}

    with TestClient(app) as test_client:  # the context manager runs the lifespan
        yield test_client


def _log_lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]


def test_healthz_is_ok_without_touching_the_database(client: TestClient) -> None:
    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "checks": {}}


def test_readyz_reports_503_quickly_and_without_details_when_db_is_down(
    client: TestClient,
) -> None:
    started = time.perf_counter()
    response = client.get("/readyz")
    elapsed = time.perf_counter() - started

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "checks": {"database": "unavailable"}}
    assert "127.0.0.1" not in response.text
    assert elapsed < 3


def test_readiness_check_stops_waiting_at_its_deadline() -> None:
    class HangingEngine:
        def connect(self) -> None:
            time.sleep(2)

    started = time.perf_counter()
    ready = database_is_ready(cast(Engine, HangingEngine()), timeout_s=0.2)

    assert ready is False
    assert time.perf_counter() - started < 1


def test_every_response_carries_a_generated_request_id(client: TestClient) -> None:
    response = client.get("/healthz")

    request_id = response.headers[REQUEST_ID_HEADER]
    assert len(request_id) == 32
    assert request_id.isalnum()


def test_a_safe_inbound_request_id_is_reused(client: TestClient) -> None:
    response = client.get("/healthz", headers={REQUEST_ID_HEADER: "trace-abc.123"})

    assert response.headers[REQUEST_ID_HEADER] == "trace-abc.123"


def test_an_unsafe_inbound_request_id_is_replaced(client: TestClient) -> None:
    response = client.get("/healthz", headers={REQUEST_ID_HEADER: '{"forged":true}'})

    assert response.headers[REQUEST_ID_HEADER] != '{"forged":true}'


def test_endpoint_logs_and_summary_line_share_the_request_id(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()  # drop startup lines

    response = client.get("/_test/log?token=should-not-be-logged")

    lines = _log_lines(capsys)
    request_id = response.headers[REQUEST_ID_HEADER]
    inside = next(line for line in lines if line["event"] == "inside_endpoint")
    finished = next(line for line in lines if line["event"] == "request_finished")
    assert inside["request_id"] == request_id
    assert finished["request_id"] == request_id
    assert finished["path"] == "/_test/log"
    assert finished["status"] == 200
    assert "should-not-be-logged" not in json.dumps(lines)


def test_request_context_does_not_leak_between_requests(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    first = client.get("/_test/log").headers[REQUEST_ID_HEADER]
    second = client.get("/_test/log").headers[REQUEST_ID_HEADER]

    finished = [line for line in _log_lines(capsys) if line["event"] == "request_finished"]
    assert first != second
    assert [line["request_id"] for line in finished[-2:]] == [first, second]


def test_successful_probes_are_quiet_but_failed_probes_are_logged(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()

    client.get("/healthz")  # 200: logged at DEBUG, below the INFO level used here
    client.get("/readyz")  # 503: the database is unreachable in these tests

    finished = [line for line in _log_lines(capsys) if line["event"] == "request_finished"]
    assert [(line["path"], line["status"]) for line in finished] == [("/readyz", 503)]


def test_uvicorn_loggers_are_routed_through_our_pipeline() -> None:
    uvicorn_error = logging.getLogger("uvicorn.error")
    uvicorn_error.addHandler(logging.NullHandler())  # what uvicorn's own config would add
    uvicorn_error.propagate = False

    with TestClient(create_app(make_settings())):
        assert uvicorn_error.handlers == []
        assert uvicorn_error.propagate is True


def test_uvicorn_access_log_stays_disabled() -> None:
    # uvicorn enables access logging when this logger "has handlers", including via
    # ancestors; it must not reach our root handler, or query strings would be logged.
    with TestClient(create_app(make_settings())):
        assert logging.getLogger("uvicorn.access").hasHandlers() is False


def test_api_docs_are_hidden_outside_development() -> None:
    # TEST is "outside development" without needing GitHub App settings (required in
    # staging and production); the switch is `is DEVELOPMENT`, so any other value counts.
    with TestClient(create_app(make_settings(Environment.TEST))) as client:
        assert client.get("/docs").status_code == 404
        assert client.get("/openapi.json").status_code == 404


def test_api_docs_are_available_in_development() -> None:
    with TestClient(create_app(make_settings(Environment.DEVELOPMENT))) as client:
        assert client.get("/docs").status_code == 200
        assert client.get("/openapi.json").status_code == 200
