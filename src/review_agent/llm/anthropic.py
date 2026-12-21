"""Anthropic adapter: structured answers from Claude models.

Responsibility:
    Translate ``StructuredRequest`` into one Anthropic API call, and the answer, refusal or
    failure back into provider-neutral types.

Owns:
    Request options, timeouts, and the mapping of Anthropic's stop reasons and errors.

Does not own:
    Prompts, prices, retries, or which model is used.

Boundaries:
    One call to ``generate_structured`` sends one HTTP request. The SDK's automatic retries
    are off because it also repeats timeouts, and each repeat can be a paid call that nobody
    recorded. SDK errors are never chained: they hold the request, and the request holds the
    code under review.
"""

from collections.abc import Sequence
from time import monotonic
from typing import Final, Self

import anthropic
import httpx2
from anthropic.types.beta import BetaContentBlock, BetaMessage, BetaUsage
from pydantic import BaseModel, SecretStr, ValidationError

from review_agent.llm.client import (
    FailureKind,
    LLMError,
    ModelUsage,
    Outcome,
    StructuredRequest,
    StructuredResult,
)

# Set explicitly: the SDK would otherwise accept another address from its environment
# variable, and the key and the code would be sent there.
BASE_URL: Final = "https://api.anthropic.com"
# The answer arrives in one piece, so the read timeout covers the whole generation. It must
# fit in the worker's time limit (``runs.worker.TIME_LIMIT_MS``) with room for other stages.
TIMEOUT: Final = httpx2.Timeout(600.0, connect=10.0, write=60.0, pool=10.0)
# The SDK refuses a larger answer without streaming.
MAX_OUTPUT_TOKENS: Final = 21_000
# After a refusal, Anthropic retries once on a model it recommends for that reason (D30).
FALLBACK_BETA: Final = "server-side-fallback-2026-07-01"

_TRUNCATED: Final = frozenset({"max_tokens", "model_context_window_exceeded"})
_ACCOUNT_STATUSES: Final = frozenset({401, 402, 403, 404})
# Turned away before any work was done. For other server errors the documentation does not
# say whether the work is billed, so we assume that it is.
_NOT_STARTED_STATUSES: Final = frozenset({503, 529})
_NEVER_SENT: Final = (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout)


class AnthropicClient:
    """``LLMClient`` for Claude models. Safe to share between threads."""

    def __init__(self, api_key: SecretStr, *, http_client: httpx2.Client | None = None) -> None:
        """Create a client. Makes no request; ``http_client`` replaces the network in tests."""
        self._client = anthropic.Anthropic(
            api_key=api_key.get_secret_value(),
            base_url=BASE_URL,
            timeout=TIMEOUT,
            max_retries=0,
            http_client=http_client,
        )

    def close(self) -> None:
        """Release the connections. The client cannot be used afterwards."""
        self._client.close()

    def __enter__(self) -> Self:
        """Return the client itself."""
        return self

    def __exit__(self, *_exc: object) -> None:
        """Release the connections."""
        self.close()

    def generate_structured[T: BaseModel](
        self, request: StructuredRequest[T]
    ) -> StructuredResult[T]:
        """Ask Claude once. See ``LLMClient.generate_structured``."""
        started = monotonic()
        answer = self._send(request)
        if isinstance(answer, LLMError):
            # Raised here, outside the handler that caught the SDK error, so that Python
            # cannot attach that error as context.
            raise answer
        return _read_answer(answer, request, latency_ms=round((monotonic() - started) * 1000))

    def _send[T: BaseModel](self, request: StructuredRequest[T]) -> BetaMessage | LLMError:
        if request.max_output_tokens > MAX_OUTPUT_TOKENS:
            msg = f"max_output_tokens must be at most {MAX_OUTPUT_TOKENS}"
            raise ValueError(msg)
        try:
            answer = self._client.beta.messages.create(
                model=request.model,
                max_tokens=request.max_output_tokens,
                system=request.instructions,
                messages=[{"role": "user", "content": request.material}],
                output_config={
                    "effort": request.effort,
                    "format": {
                        "type": "json_schema",
                        "schema": anthropic.transform_schema(request.output_type),
                    },
                },
                betas=[FALLBACK_BETA],
                fallbacks="default",
            )
        except anthropic.APIStatusError as exc:
            return _status_error(exc)
        except (anthropic.APIConnectionError, httpx2.TransportError) as exc:
            if isinstance(exc, _NEVER_SENT) or isinstance(exc.__cause__, _NEVER_SENT):
                return LLMError(FailureKind.UNAVAILABLE, may_be_billed=False)
            return LLMError(FailureKind.NO_ANSWER, may_be_billed=True)
        except anthropic.APIError:  # an answer that the SDK cannot read
            return LLMError(FailureKind.NO_ANSWER, may_be_billed=True)
        if not _is_readable(answer):
            return LLMError(FailureKind.NO_ANSWER, may_be_billed=True)
        return answer


def _is_readable(answer: object) -> bool:
    """Check the parts we rely on. The SDK's types promise them, but it does not check.

    A proxy's error page with status 200, for example, comes back as a plain string.
    """
    return (
        isinstance(answer, BetaMessage)
        and isinstance(answer.content, list)
        and isinstance(answer.usage, BetaUsage)
    )


def _status_error(exc: anthropic.APIStatusError) -> LLMError:
    status = exc.status_code
    code = exc.error_code
    may_be_billed = False
    # A spend limit can arrive as 400 or 429. Waiting does not help, so it must not be
    # mistaken for a rate limit.
    if status in _ACCOUNT_STATUSES or "spend_limit" in (code or ""):
        kind = FailureKind.ACCOUNT
    elif status == 429:
        kind = FailureKind.RATE_LIMITED
    elif status >= 500:
        kind = FailureKind.UNAVAILABLE
        may_be_billed = status not in _NOT_STARTED_STATUSES
    else:
        kind = FailureKind.BAD_REQUEST
    return LLMError(
        kind,
        may_be_billed=may_be_billed,
        status_code=status,
        error_code=code,
        request_id=exc.request_id,
    )


def _read_answer[T: BaseModel](
    message: BetaMessage, request: StructuredRequest[T], *, latency_ms: int
) -> StructuredResult[T]:
    value: T | None = None
    category: str | None = None
    # The stop reason comes first: a refusal has no usable content, and cut-off text can
    # still be valid JSON by accident.
    if message.stop_reason == "refusal":
        outcome = Outcome.REFUSED
        category = message.stop_details.category if message.stop_details else None
    elif message.stop_reason in _TRUNCATED:
        outcome = Outcome.TRUNCATED
    elif message.stop_reason != "end_turn":
        outcome = Outcome.INVALID
    else:
        try:
            value = request.output_type.model_validate_json(_final_text(message.content))
            outcome = Outcome.COMPLETED
        except ValidationError:  # not logged: it quotes the answer
            outcome = Outcome.INVALID
    return StructuredResult(
        outcome=outcome,
        value=value,
        model=message.model,
        usage=_read_usage(message.usage, requested=request.model, answered=message.model),
        latency_ms=latency_ms,
        request_id=message._request_id,
        refusal_category=category,
    )


def _final_text(content: Sequence[BetaContentBlock]) -> str:
    """Return the text of the model that answered, without that of one that declined."""
    text = ""
    for block in content:
        if block.type == "fallback":
            text = ""
        elif block.type == "text":
            text += block.text
    return text


def _read_usage(usage: BetaUsage, *, requested: str, answered: str) -> tuple[ModelUsage, ...]:
    """Return one entry per model that ran.

    The top-level counts cover only the model that answered, so after a refusal they would
    miss part of the cost. ``iterations`` lists every attempt.
    """
    attempts = tuple(
        ModelUsage(
            model=entry.model or requested,
            input_tokens=entry.input_tokens,
            output_tokens=entry.output_tokens,
            cache_read_tokens=entry.cache_read_input_tokens,
            cache_write_tokens=entry.cache_creation_input_tokens,
        )
        for entry in usage.iterations or ()
        if entry.type in ("message", "fallback_message")
    )
    return attempts or (
        ModelUsage(
            model=answered,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_tokens=usage.cache_read_input_tokens or 0,
            cache_write_tokens=usage.cache_creation_input_tokens or 0,
        ),
    )
