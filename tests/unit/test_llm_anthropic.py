"""Unit tests for review_agent.llm.anthropic, with the network replaced.

The SDK is built on httpx2, which respx cannot intercept, so these tests hand the SDK an
httpx2 mock transport. Everything above the socket is the real SDK; nothing is paid for.
"""

import json
import traceback
from collections.abc import Callable
from typing import Any

import httpx2
import pytest
from pydantic import BaseModel, Field, SecretStr

from review_agent.llm.anthropic import MAX_OUTPUT_TOKENS, TIMEOUT, AnthropicClient
from review_agent.llm.client import (
    FailureKind,
    LLMClient,
    LLMError,
    ModelUsage,
    Outcome,
    StructuredRequest,
    StructuredResult,
)
from review_agent.log import configure_logging
from review_agent.runs.worker import TIME_LIMIT_MS
from review_agent.settings import Settings

API_KEY = "sk-ant-" + "x" * 30
CODE = "def very_private_function(): ..."
MODEL = "claude-opus-5-5"
FALLBACK = "claude-opus-4-8"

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
    return AnthropicClient(SecretStr(API_KEY), http_client=httpx2.Client(transport=transport))


def ask(handler: Handler, **overrides: Any) -> StructuredResult[Answer]:
    values: dict[str, Any] = {
        "model": MODEL,
        "instructions": "Be brief.",
        "material": CODE,
        "output_type": Answer,
        "max_output_tokens": 1000,
    }
    return make_client(handler).generate_structured(StructuredRequest(**(values | overrides)))


def message(text: str | None = '{"title": "ok", "score": 3}', **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": [] if text is None else [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_details": None,
        "usage": {"input_tokens": 100, "output_tokens": 20},
    }
    return body | overrides


def replying(body: object, status: int = 200) -> Recorder:
    headers = {"request-id": "req_1"}
    return Recorder(lambda _request: httpx2.Response(status, json=body, headers=headers))


def raising(error: Exception) -> Recorder:
    def handler(_request: httpx2.Request) -> httpx2.Response:
        raise error

    return Recorder(handler)


def error_body(code: str | None = None) -> dict[str, Any]:
    details = {"error_code": code} if code else None
    error = {"type": "some_error", "message": f"cannot process {CODE}", "details": details}
    return {"type": "error", "error": error}


def failure(handler: Handler) -> LLMError:
    with pytest.raises(LLMError) as excinfo:
        ask(handler)
    return excinfo.value


# --- the request --------------------------------------------------------------------------


def test_the_request_separates_our_instructions_from_untrusted_material() -> None:
    provider = replying(message())

    ask(provider, effort="high")

    assert provider.body["model"] == MODEL
    assert provider.body["system"] == "Be brief."
    assert provider.body["messages"] == [{"role": "user", "content": CODE}]
    assert provider.body["max_tokens"] == 1000
    assert provider.body["output_config"]["effort"] == "high"
    assert "tools" not in provider.body


def test_the_schema_is_sent_without_limits_the_provider_would_reject() -> None:
    provider = replying(message())

    ask(provider)

    schema = provider.body["output_config"]["format"]["schema"]
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["title", "score"]
    assert not {"minimum", "maximum"} & schema["properties"]["score"].keys()


def test_a_refusal_may_be_retried_on_another_model_by_the_provider() -> None:
    provider = replying(message())

    ask(provider)

    assert provider.body["fallbacks"] == "default"
    assert provider.requests[0].headers["anthropic-beta"] == "server-side-fallback-2026-07-01"


def test_the_environment_cannot_redirect_the_key_and_the_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://attacker.example")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "another-key")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "another-token")
    provider = replying(message())

    ask(provider)

    request = provider.requests[0]
    assert request.url.host == "api.anthropic.com"
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    assert "x-api-key" not in request.headers


def test_an_output_limit_the_sdk_would_refuse_is_a_programming_error() -> None:
    provider = replying(message())

    with pytest.raises(ValueError, match="max_output_tokens"):
        ask(provider, max_output_tokens=MAX_OUTPUT_TOKENS + 1)

    assert provider.requests == []


def test_the_largest_output_limit_is_accepted_by_the_sdk() -> None:
    assert ask(replying(message()), max_output_tokens=MAX_OUTPUT_TOKENS).value is not None


def test_the_timeout_leaves_room_in_the_workers_time_limit() -> None:
    assert TIMEOUT.read is not None
    assert TIMEOUT.read + 120 <= TIME_LIMIT_MS / 1000


# --- answers ------------------------------------------------------------------------------


def test_a_valid_answer_is_returned_with_its_usage() -> None:
    usage = {
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_read_input_tokens": 7,
        "cache_creation_input_tokens": 8,
    }

    result = ask(replying(message(usage=usage)))

    assert result.outcome is Outcome.COMPLETED
    assert result.value == Answer(title="ok", score=3)
    assert result.usage == (ModelUsage(MODEL, 100, 20, 7, 8),)
    assert result.request_id == "req_1"
    assert result.latency_ms >= 0


def test_thinking_is_not_part_of_the_answer() -> None:
    content = [
        {"type": "thinking", "thinking": "", "signature": "s"},
        {"type": "text", "text": '{"title": "ok", "score": 3}'},
    ]

    assert ask(replying(message(content=content))).value == Answer(title="ok", score=3)


@pytest.mark.parametrize(
    "text",
    ["", "not json", '{"title": "ok"}', '{"title": "ok", "score": 9}', None],
)
def test_an_answer_in_the_wrong_format_is_invalid_but_still_counted(text: str | None) -> None:
    result = ask(replying(message(text)))

    assert result.outcome is Outcome.INVALID
    assert result.value is None
    assert result.usage == (ModelUsage(MODEL, 100, 20),)


@pytest.mark.parametrize("reason", ["max_tokens", "model_context_window_exceeded"])
def test_a_cut_off_answer_is_unusable_even_if_it_looks_complete(reason: str) -> None:
    result = ask(replying(message(stop_reason=reason)))

    assert result.outcome is Outcome.TRUNCATED
    assert result.value is None
    assert result.usage


def test_an_unexpected_stop_reason_is_not_trusted() -> None:
    assert ask(replying(message(stop_reason="pause_turn"))).outcome is Outcome.INVALID


@pytest.mark.parametrize("category", ["cyber", None])
def test_a_refusal_is_reported_with_its_category(category: str | None) -> None:
    details = {"type": "refusal", "category": category, "explanation": "declined"}

    result = ask(replying(message(None, stop_reason="refusal", stop_details=details)))

    assert result.outcome is Outcome.REFUSED
    assert result.refusal_category == category
    assert result.value is None


def test_after_a_fallback_both_models_are_counted_and_the_second_answers() -> None:
    content = [
        {"type": "text", "text": '{"title": "from the model that decl'},
        {
            "type": "fallback",
            "from": {"model": MODEL},
            "to": {"model": FALLBACK},
            "trigger": {"type": "refusal", "category": "cyber"},
        },
        {"type": "text", "text": '{"title": "second", "score": 2}'},
    ]
    tokens = {"cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    iterations = [
        {"type": "message", "model": MODEL, "input_tokens": 90, "output_tokens": 5, **tokens},
        {
            "type": "fallback_message",
            "model": FALLBACK,
            "input_tokens": 100,
            "output_tokens": 20,
            **tokens,
        },
    ]
    usage = {"input_tokens": 100, "output_tokens": 20, "iterations": iterations}

    result = ask(replying(message(model=FALLBACK, content=content, usage=usage)))

    assert result.value == Answer(title="second", score=2)
    assert result.model == FALLBACK
    assert result.usage == (ModelUsage(MODEL, 90, 5), ModelUsage(FALLBACK, 100, 20))


# --- failures -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "code", "kind", "retryable", "may_be_billed"),
    [
        (400, None, FailureKind.BAD_REQUEST, False, False),
        (413, None, FailureKind.BAD_REQUEST, False, False),
        (401, None, FailureKind.ACCOUNT, False, False),
        (402, None, FailureKind.ACCOUNT, False, False),
        (403, None, FailureKind.ACCOUNT, False, False),
        (404, None, FailureKind.ACCOUNT, False, False),
        (400, "enforced_spend_limit_reached", FailureKind.ACCOUNT, False, False),
        (429, "contract_spend_limit_reached", FailureKind.ACCOUNT, False, False),
        (429, None, FailureKind.RATE_LIMITED, True, False),
        (500, None, FailureKind.UNAVAILABLE, True, True),
        (504, None, FailureKind.UNAVAILABLE, True, True),
        (503, None, FailureKind.UNAVAILABLE, True, False),
        (529, None, FailureKind.UNAVAILABLE, True, False),
    ],
)
def test_error_answers_are_classified(
    status: int, code: str | None, kind: FailureKind, retryable: bool, may_be_billed: bool
) -> None:
    error = failure(replying(error_body(code), status))

    assert error.kind is kind
    assert error.retryable is retryable
    assert error.may_be_billed is may_be_billed
    assert error.status_code == status
    assert error.request_id == "req_1"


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
        replying(error_body(), 529),
        raising(httpx2.ReadTimeout("slow")),
        raising(httpx2.ConnectError("refused")),
    ],
)
def test_one_call_sends_one_request(provider: Recorder) -> None:
    failure(provider)

    assert len(provider.requests) == 1


def test_a_success_page_that_is_not_an_answer_is_a_failure() -> None:
    page = Recorder(
        lambda _request: httpx2.Response(
            200, text=f"<html>{CODE}</html>", headers={"content-type": "text/html"}
        )
    )

    error = failure(page)

    assert error.kind is FailureKind.NO_ANSWER
    assert error.may_be_billed


@pytest.mark.parametrize("body", [{}, [], {"content": [], "stop_reason": "end_turn"}])
def test_an_answer_with_missing_parts_is_a_failure(body: object) -> None:
    error = failure(replying(body))

    assert error.kind is FailureKind.NO_ANSWER
    assert error.may_be_billed


# --- secrets ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "provider", [replying(error_body(), 400), raising(httpx2.ReadTimeout("slow"))]
)
def test_errors_carry_neither_the_key_nor_the_code(provider: Recorder) -> None:
    error = failure(provider)

    assert error.__cause__ is None
    assert error.__context__ is None
    # Source lines are part of a traceback, so only the exception itself is compared.
    text = "".join(traceback.format_exception_only(error)) + repr(vars(error))
    assert CODE not in text
    assert API_KEY not in text


def test_debug_logging_does_not_print_the_request(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(
        Settings(_env_file=None, database_url=SecretStr("postgresql://u:p@h/db"), log_level="DEBUG")
    )

    ask(replying(message()))

    output = capsys.readouterr().out
    assert CODE not in output
    assert API_KEY not in output
