"""Unit tests for the webhook endpoint's rejections, and its answer without a database.

The app here points at an unreachable database (127.0.0.1:1). Rejections must
happen before storage, so any accidental database access would show up as a 503
instead of the asserted status.
"""

import json
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError, ProgrammingError

from review_agent.main import create_app
from review_agent.settings import Environment, LogFormat, Settings
from review_agent.webhooks.intake import IntakeOutcome
from review_agent.webhooks.router import MAX_BODY_BYTES
from review_agent.webhooks.signature import compute_signature
from tests.conftest import TEST_WEBHOOK_SECRET, GitHubSettingsFactory

URL = "/webhooks/github"
BODY = json.dumps({"action": "opened", "sender": {"login": "octocat"}}).encode()


def headers(body: bytes, **overrides: str) -> dict[str, str]:
    values = {
        "X-GitHub-Event": "pull_request",
        "X-GitHub-Delivery": "72d3162e-cc78-11e3-81ab-4c9367dc0958",
        "X-Hub-Signature-256": compute_signature(TEST_WEBHOOK_SECRET, body),
        "Content-Type": "application/json",
    }
    values.update(overrides)
    return values


@pytest.fixture
def client(github_settings: GitHubSettingsFactory) -> Iterator[TestClient]:
    with TestClient(create_app(github_settings())) as test_client:
        yield test_client


def test_unconfigured_webhook_secret_returns_503_and_accepts_nothing() -> None:
    settings = Settings(
        _env_file=None,
        database_url="postgresql://u:p@127.0.0.1:1/none",
        app_env=Environment.TEST,
        log_format=LogFormat.JSON,
    )
    with TestClient(create_app(settings)) as client:
        response = client.post(URL, content=BODY, headers=headers(BODY))

    assert response.status_code == 503
    assert response.json() == {"status": "not_configured"}


@pytest.mark.parametrize(
    "signature",
    [None, "sha256=" + "0" * 64, compute_signature("wrong-secret", BODY)],
    ids=["missing", "wrong-digest", "wrong-secret"],
)
def test_bad_or_missing_signature_returns_401(client: TestClient, signature: str | None) -> None:
    request_headers = headers(BODY)
    if signature is None:
        del request_headers["X-Hub-Signature-256"]
    else:
        request_headers["X-Hub-Signature-256"] = signature

    response = client.post(URL, content=BODY, headers=request_headers)

    assert response.status_code == 401
    assert response.json() == {"status": "invalid_signature"}


def test_a_body_signed_correctly_but_then_altered_returns_401(client: TestClient) -> None:
    request_headers = headers(BODY)
    tampered = BODY.replace(b"opened", b"closed")

    response = client.post(URL, content=tampered, headers=request_headers)

    assert response.status_code == 401


def test_oversized_body_with_declared_length_returns_413(client: TestClient) -> None:
    body = b"x" * (MAX_BODY_BYTES + 1)

    response = client.post(URL, content=body, headers=headers(body))

    assert response.status_code == 413


def test_oversized_body_without_declared_length_returns_413(client: TestClient) -> None:
    # A generator body is sent with chunked encoding and no Content-Length, so only
    # counting the streamed bytes can catch it.
    def chunks() -> Iterator[bytes]:
        for _ in range(6):
            yield b"x" * (1024 * 1024)

    response = client.post(
        URL, content=chunks(), headers=headers(b"irrelevant", **{"Content-Type": "text/plain"})
    )

    assert response.status_code == 413


@pytest.mark.parametrize(
    ("header", "value"),
    [
        ("X-GitHub-Delivery", ""),
        ("X-GitHub-Delivery", "bad id with spaces"),
        ("X-GitHub-Delivery", "a" * 65),
        ("X-GitHub-Event", ""),
        ("X-GitHub-Event", "Pull-Request"),
    ],
)
def test_invalid_identifying_headers_return_400(
    client: TestClient, header: str, value: str
) -> None:
    response = client.post(URL, content=BODY, headers=headers(BODY, **{header: value}))

    assert response.status_code == 400
    assert response.json() == {"status": "invalid_headers"}


@pytest.mark.parametrize("body", [b"not json", b"[1, 2, 3]", b'"a string"'])
def test_signed_but_non_object_json_returns_400(client: TestClient, body: bytes) -> None:
    response = client.post(URL, content=body, headers=headers(body))

    assert response.status_code == 400
    assert response.json() == {"status": "invalid_json"}


def test_rejections_never_log_the_payload(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    secret_marker = "PAYLOAD-CONTENT-MARKER"
    body = json.dumps({"comment": secret_marker}).encode()

    client.post(URL, content=body, headers=headers(body, **{"X-Hub-Signature-256": "bad"}))
    client.post(URL, content=body, headers=headers(body, **{"X-GitHub-Event": "BAD"}))

    assert secret_marker not in capsys.readouterr().out


# --- database unavailable -----------------------------------------------------


def test_an_unreachable_database_returns_503_with_one_short_log_line(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    response = client.post(URL, content=BODY, headers=headers(BODY))

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}
    output = capsys.readouterr().out
    (line,) = [json.loads(x) for x in output.splitlines() if "webhook_" in x]
    assert (line["reason"], line["error_type"]) == ("database_unavailable", "OperationalError")
    assert "Traceback" not in output
    assert "127.0.0.1:1" not in output


def test_a_database_lost_during_processing_returns_503(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise OperationalError("SELECT 1", {}, Exception("gone"))

    monkeypatch.setattr(
        "review_agent.webhooks.router.record_delivery", lambda *_a, **_k: IntakeOutcome.ACCEPTED
    )
    monkeypatch.setattr("review_agent.webhooks.router.process_delivery", fail)

    assert client.post(URL, content=BODY, headers=headers(BODY)).status_code == 503


def test_a_bug_is_not_disguised_as_an_outage(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def bug(*_args: object, **_kwargs: object) -> None:
        raise ProgrammingError("SELECT oops", {}, Exception("no such column"))

    monkeypatch.setattr("review_agent.webhooks.router.record_delivery", bug)

    with pytest.raises(ProgrammingError):  # TestClient re-raises what becomes a 500
        client.post(URL, content=BODY, headers=headers(BODY))
