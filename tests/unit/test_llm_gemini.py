"""Unit tests for review_agent.llm.gemini, with the network replaced.

As for Anthropic, everything above the socket is the real SDK; nothing leaves this machine.
"""

import json
import logging
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest
from pydantic import BaseModel, Field, SecretStr

from review_agent.llm.client import (
    FailureKind,
    LLMClient,
    LLMError,
    ModelUsage,
    Outcome,
    StructuredRequest,
    StructuredResult,
)
from review_agent.llm.gemini import TIMEOUT, GeminiClient
from review_agent.log import configure_logging
from review_agent.review.schema import CandidateReview
from review_agent.runs.worker import TIME_LIMIT_MS
from review_agent.settings import Settings

API_KEY = "AQ" + "." + "x" * 40
CODE = "def very_private_function(): ..."
MODEL = "gemini-4-hydrogen"

Handler = Callable[[httpx2.Request], httpx2.Response]


class Answer(BaseModel):
    title: str
    score: int = Field(ge=1, le=5)


class Recorder:
    """Answers every request in the same way and remembers the requests."""

    def __init__(self, handler: Handler) -> None:  # noqa: D107
        self.requests: list[httpx2.Request] = []
        self._handler = handler

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self._handler(request)

    @property
    def body(self) -> dict[str, Any]:
        parsed: dict[str, Any] = json.loads(self.requests[0].content)
        return parsed


def make_client(handler: Handler) -> LLMClient:
    transport = httpx2.MockTransport(handler)
    return GeminiClient(SecretStr(API_KEY), http_client=httpx2.Client(transport=transport))


def ask(handler: Handler, **overrides: Any) -> StructuredResult[Answer]:
    values: dict[str, Any] = {
        "model": MODEL,
        "instructions": "Be brief.",
        "material": CODE,
        "output_type": Answer,
        "max_output_tokens": 1000,
    }
    return make_client(handler).generate_structured(StructuredRequest(**(values | overrides)))


def output(text: str) -> dict[str, Any]:
    return {"type": "model_output", "content": [{"type": "text", "text": text}]}


def interaction(
    text: str | None = '{"title": "ok", "score": 3}', **overrides: Any
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "v1_abc",
        "status": "completed",
        "model": MODEL,
        "steps": [] if text is None else [{"type": "thought", "signature": "s"}, output(text)],
        "usage": {
            "total_input_tokens": 100,
            "total_output_tokens": 20,
            "total_thought_tokens": 30,
            "total_tokens": 150,
        },
    }
    return body | overrides


def replying(body: object, status: int = 200) -> Recorder:
    return Recorder(lambda _request: httpx2.Response(status, json=body))


def raising(error: Exception) -> Recorder:
    def handler(_request: httpx2.Request) -> httpx2.Response:
        raise error

    return Recorder(handler)


def error_body(code: object = "some_error") -> dict[str, Any]:
    return {"error": {"code": code, "message": f"cannot process {CODE}"}}


def failure(handler: Handler) -> LLMError:
    with pytest.raises(LLMError) as excinfo:
        ask(handler)
    return excinfo.value


# --- the request --------------------------------------------------------------------------


def test_the_request_separates_our_instructions_from_untrusted_material() -> None:
    provider = replying(interaction())

    ask(provider, effort="low")

    body = provider.body
    assert body["model"] == MODEL
    assert body["system_instruction"] == "Be brief."
    assert body["input"] == CODE
    assert body["generation_config"] == {"thinking_level": "low", "max_output_tokens": 1000}
    assert "tools" not in body


def test_google_is_told_to_keep_nothing_and_to_write_no_cache() -> None:
    provider = replying(interaction())

    ask(provider)

    assert provider.body["store"] is False
    assert provider.body["cache_control"] == {"mode": "off"}


def test_the_whole_review_schema_reaches_google() -> None:
    provider = replying(interaction('{"findings": []}'))

    request = StructuredRequest(MODEL, "", CODE, CandidateReview, 1000)
    result = make_client(provider).generate_structured(request)

    assert provider.body["response_format"] == {
        "type": "text",
        "mime_type": "application/json",
        "schema": CandidateReview.model_json_schema(),
    }
    assert result.value == CandidateReview(findings=[])


def test_the_environment_cannot_redirect_or_copy_the_key_and_the_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name, value in {
        "GOOGLE_API_KEY": "another-key",
        "GEMINI_API_KEY": "another-key",
        "GOOGLE_GENAI_API_KEY": "another-key",
        "GOOGLE_GENAI_ACCESS_TOKEN": "another-token",
        "GOOGLE_GEMINI_BASE_URL": "https://attacker.example",
        "GOOGLE_VERTEX_BASE_URL": "https://attacker.example",
        "GOOGLE_GENAI_USE_ENTERPRISE": "true",
        "GOOGLE_GENAI_USE_VERTEXAI": "true",
        "GOOGLE_GENAI_API_VERSION": "v9",
        "GOOGLE_CLOUD_PROJECT": "another-project",
        "GOOGLE_CLOUD_LOCATION": "another-location",
        "GOOGLE_GENAI_CLIENT_MODE": "record",
        "GOOGLE_GENAI_REPLAYS_DIRECTORY": str(tmp_path),
        "GOOGLE_GENAI_REPLAY_ID": "replay",
    }.items():
        monkeypatch.setenv(name, value)
    provider = replying(interaction())

    ask(provider)

    with GeminiClient(SecretStr(API_KEY)) as client:
        assert client._client.vertexai is False
    request = provider.requests[0]
    assert str(request.url) == "https://generativelanguage.googleapis.com/v1beta/interactions"
    assert request.headers["x-goog-api-key"] == API_KEY
    assert "authorization" not in request.headers
    assert list(tmp_path.iterdir()) == []


def test_a_redirect_is_not_followed() -> None:
    elsewhere = {"location": "https://attacker.example/"}
    provider = Recorder(lambda _request: httpx2.Response(307, headers=elsewhere))

    error = failure(provider)

    assert error.kind is FailureKind.NO_ANSWER
    assert len(provider.requests) == 1


def test_the_real_client_keeps_our_timeouts() -> None:
    with GeminiClient(SecretStr(API_KEY)) as client:
        client._http._transport = httpx2.MockTransport(provider := replying(interaction()))
        client.generate_structured(StructuredRequest(MODEL, "", CODE, Answer, 1000))

    assert provider.requests[0].extensions["timeout"] == TIMEOUT.as_dict()
    assert TIMEOUT.read is not None
    assert TIMEOUT.read + 120 <= TIME_LIMIT_MS / 1000


def test_closing_the_client_closes_its_connections() -> None:
    with GeminiClient(SecretStr(API_KEY)) as client:
        assert not client._http.is_closed

    assert client._http.is_closed


# --- answers ------------------------------------------------------------------------------


def test_thinking_is_charged_as_output_but_is_not_part_of_the_answer() -> None:
    result = ask(replying(interaction()))

    assert result.outcome is Outcome.COMPLETED
    assert result.value == Answer(title="ok", score=3)
    assert result.model == MODEL
    assert result.usage == (ModelUsage(MODEL, input_tokens=100, output_tokens=50),)
    assert result.request_id == "v1_abc"
    assert result.latency_ms >= 0


def test_cached_tokens_are_not_counted_twice() -> None:
    usage = {"total_input_tokens": 100, "total_cached_tokens": 40, "total_output_tokens": 20}

    result = ask(replying(interaction(usage=usage)))

    assert result.usage == (ModelUsage(MODEL, 60, 20, cache_read_tokens=40),)


@pytest.mark.parametrize(
    "text", ["", "not json", '{"title": "ok"}', '{"title": "ok", "score": 9}', None]
)
def test_an_answer_in_the_wrong_format_is_invalid_but_still_counted(text: str | None) -> None:
    result = ask(replying(interaction(text)))

    assert result.outcome is Outcome.INVALID
    assert result.value is None
    assert result.usage == (ModelUsage(MODEL, 100, 50),)


@pytest.mark.filterwarnings("ignore:Interaction stopped before completion:UserWarning")
@pytest.mark.parametrize("status", ["incomplete", "requires_continuation"])
def test_a_cut_off_answer_is_unusable_even_if_it_looks_complete(status: str) -> None:
    provider = replying(interaction(status=status, continuation_token="more"))

    result = ask(provider)

    assert result.outcome is Outcome.TRUNCATED
    assert result.value is None
    assert result.usage
    assert len(provider.requests) == 1  # the SDK would otherwise buy the rest


@pytest.mark.parametrize("status", ["failed", "in_progress", "requires_action", "new_status"])
def test_an_unexpected_status_is_not_trusted(status: str) -> None:
    assert ask(replying(interaction(status=status))).outcome is Outcome.INVALID


@pytest.mark.parametrize("status", ["failed", "completed", "incomplete"])
def test_a_block_reported_in_the_answer_is_a_refusal_and_is_counted(status: str) -> None:
    errors = [{"code": "api_error", "message": "?"}, {"code": "safety", "message": "no"}]

    result = ask(replying(interaction(status=status, errors=errors)))

    assert result.outcome is Outcome.REFUSED
    assert result.refusal_category == "safety"
    assert result.value is None
    assert result.usage == (ModelUsage(MODEL, 100, 50),)


def test_a_block_reported_as_an_error_is_a_refusal_and_is_free() -> None:
    result = ask(replying(error_body("prohibited_content"), 400))

    assert result.outcome is Outcome.REFUSED
    assert result.refusal_category == "prohibited_content"
    assert result.model == MODEL
    assert result.usage == ()


# --- failures -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "code", "kind", "retryable"),
    [
        (400, "invalid_request", FailureKind.BAD_REQUEST, False),
        (400, "failed_precondition", FailureKind.ACCOUNT, False),
        (401, "authentication", FailureKind.ACCOUNT, False),
        (402, "payment_required", FailureKind.ACCOUNT, False),
        (403, "permission_denied", FailureKind.ACCOUNT, False),
        (404, "model_not_found", FailureKind.ACCOUNT, False),
        (429, "quota_exceeded", FailureKind.ACCOUNT, False),
        (429, "rate_limit_exceeded", FailureKind.RATE_LIMITED, True),
        (429, "too_many_requests", FailureKind.RATE_LIMITED, True),
        (500, "api_error", FailureKind.UNAVAILABLE, True),
        (503, "service_unavailable", FailureKind.UNAVAILABLE, True),
        (504, "deadline_exceeded", FailureKind.UNAVAILABLE, True),
    ],
)
def test_error_answers_are_classified_and_free(
    status: int, code: str, kind: FailureKind, retryable: bool
) -> None:
    error = failure(replying(error_body(code), status))

    assert error.kind is kind
    assert error.retryable is retryable
    assert not error.may_be_billed
    assert error.status_code == status
    assert error.error_code == code


@pytest.mark.parametrize(
    "body", [error_body(429), error_body(CODE), {"error": CODE}, {}, [], CODE, None]
)
def test_an_unusual_error_body_is_neither_trusted_nor_repeated(body: object) -> None:
    error = failure(replying(body, 429))

    assert error.kind is FailureKind.RATE_LIMITED
    assert error.error_code is None
    assert CODE not in str(error)


@pytest.mark.parametrize(
    ("cause", "kind", "may_be_billed"),
    [
        (httpx2.ConnectError("refused"), FailureKind.UNAVAILABLE, False),
        (httpx2.ConnectTimeout("slow"), FailureKind.UNAVAILABLE, False),
        (httpx2.ReadTimeout("slow"), FailureKind.NO_ANSWER, True),
        (httpx2.RemoteProtocolError("dropped"), FailureKind.NO_ANSWER, True),
    ],
)
def test_broken_connections_say_whether_money_may_be_spent(
    cause: Exception, kind: FailureKind, may_be_billed: bool
) -> None:
    error = failure(raising(cause))

    assert error.kind is kind
    assert error.may_be_billed is may_be_billed
    assert error.retryable


@pytest.mark.parametrize(
    "provider",
    [
        replying(error_body(), 429),
        replying(error_body(), 503),
        raising(httpx2.ReadTimeout("slow")),
        raising(httpx2.ConnectError("refused")),
    ],
)
def test_one_call_sends_one_request(provider: Recorder) -> None:
    failure(provider)

    assert len(provider.requests) == 1


@pytest.mark.parametrize(
    "answer",
    [
        httpx2.Response(200, text=f"<html>{CODE}</html>", headers={"content-type": "text/html"}),
        httpx2.Response(200, text=CODE, headers={"content-type": "application/json"}),
        httpx2.Response(200, json={}),
        httpx2.Response(200, json=[]),
        httpx2.Response(200, json=interaction(usage=None)),
        httpx2.Response(200, json=interaction(usage={})),
        httpx2.Response(200, json=interaction(usage={"total_input_tokens": "many"})),
        httpx2.Response(
            200, json=interaction(usage={"total_input_tokens": 1, "total_output_tokens": "many"})
        ),
        httpx2.Response(200, json=interaction(steps="none", errors="none", usage=[])),
    ],
)
def test_a_success_that_is_not_a_countable_answer_is_a_failure(answer: httpx2.Response) -> None:
    error = failure(Recorder(lambda _request: answer))

    assert error.kind is FailureKind.NO_ANSWER
    assert error.may_be_billed


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": None},
        {"steps": "none"},
        {"steps": [CODE, None]},
        {"errors": "none"},
        {"errors": [CODE, {}, {"code": ["safety"]}]},
    ],
)
def test_an_answer_with_malformed_parts_is_still_counted(overrides: dict[str, Any]) -> None:
    assert ask(replying(interaction(**overrides))).usage == (ModelUsage(MODEL, 100, 50),)


# --- secrets ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "provider",
    [
        replying(error_body(), 400),
        replying("not an interaction"),
        raising(httpx2.ReadTimeout("slow")),
    ],
)
def test_errors_carry_neither_the_key_nor_the_code(provider: Recorder) -> None:
    error = failure(provider)

    assert error.__cause__ is None
    assert error.__context__ is None
    # Source lines are part of a traceback, so only the exception itself is compared.
    text = "".join(traceback.format_exception_only(error)) + repr(vars(error))
    assert CODE not in text
    assert API_KEY not in text


def test_debug_logging_does_not_print_the_request(
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure_logging(
        Settings(_env_file=None, database_url=SecretStr("postgresql://u:p@h/db"), log_level="DEBUG")
    )
    monkeypatch.setenv("GOOGLE_GENAI_DEBUG", "true")
    logging.getLogger().addHandler(caplog.handler)  # sees lines before they are redacted

    ask(replying(interaction()))

    printed = capsys.readouterr()
    output_text = printed.out + printed.err + caplog.text
    assert CODE not in output_text
    assert API_KEY not in output_text
