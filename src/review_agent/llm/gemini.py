"""Gemini adapter: structured answers from Google's models.

Responsibility:
    Translate ``StructuredRequest`` into one call to Google's Interactions API, and the
    answer, block or failure back into provider-neutral types.

Owns:
    Request options, timeouts, and the mapping of Google's statuses and error codes.

Does not own:
    Prompts, prices, retries, or which model is used. Nor which repositories may be sent:
    Google may use what the free tier receives to improve its products (D32), so the caller
    decides that before it asks.

Boundaries:
    One call to ``generate_structured`` sends one HTTP request. The SDK would by default
    repeat failed requests and continue long answers, and both can cost money that nobody
    recorded. Google is told not to store the request. SDK errors are never chained: they
    hold the request, and the request holds the key and the code under review.
"""

import re
from time import monotonic
from typing import Final, Self, TypeGuard

import httpx2
from google import genai

# The SDK has no public names for the errors of this API. A renamed class fails at import.
from google.genai._interactions import APIConnectionError, APIError, APIStatusError
from google.genai.interactions import Interaction, Usage
from google.genai.types import HttpOptions, HttpRetryOptions
from pydantic import BaseModel, SecretStr, ValidationError

from review_agent.llm.client import (
    FailureKind,
    LLMError,
    ModelUsage,
    Outcome,
    StructuredRequest,
    StructuredResult,
)

# Both set explicitly: the SDK would otherwise accept other values from its environment
# variables, and the key and the code would be sent there.
BASE_URL: Final = "https://generativelanguage.googleapis.com"
API_VERSION: Final = "v1beta"
# As for Anthropic: the read timeout covers the whole generation, and must fit in the
# worker's time limit (``runs.worker.TIME_LIMIT_MS``) with room for other stages.
TIMEOUT: Final = httpx2.Timeout(600.0, connect=10.0, write=60.0, pool=10.0)

# https://ai.google.dev/gemini-api/docs/api-errors, checked 2026-12-12.
_BLOCKED: Final = frozenset(
    {
        "safety",
        "recitation",
        "language",
        "prohibited_content",
        "spii",
        "blocklist",
        "content_blocked",
    }
)
# A used-up daily quota also has status 429, but waiting a minute does not help.
_ACCOUNT_CODES: Final = frozenset({"quota_exceeded", "failed_precondition"})
_ACCOUNT_STATUSES: Final = frozenset({401, 402, 403, 404})
# The second one is a limit per request, after which Google expects another paid request.
_TRUNCATED: Final = frozenset({"incomplete", "requires_continuation"})
_NEVER_SENT: Final = (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout)
# Codes end up in logs and the database, so nothing else from an error answer may pass.
_CODE: Final = re.compile(r"[a-z_]{1,64}")


class GeminiClient:
    """``LLMClient`` for Gemini models. Safe to share between threads."""

    def __init__(self, api_key: SecretStr, *, http_client: httpx2.Client | None = None) -> None:
        """Create a client. Makes no request; ``http_client`` replaces the network in tests."""
        # Our own HTTP client also keeps the separate timeouts, which the SDK would merge
        # into one, and does not follow redirects, which the SDK's client would.
        self._http = http_client or httpx2.Client(timeout=TIMEOUT)
        self._client = genai.Client(
            api_key=api_key.get_secret_value(),
            vertexai=False,  # Google Cloud: another service, with other terms
            http_options=HttpOptions(
                base_url=BASE_URL,
                api_version=API_VERSION,
                retry_options=HttpRetryOptions(attempts=1),
                httpx_client=self._http,
            ),
        )

    def close(self) -> None:
        """Release the connections. The client cannot be used afterwards."""
        self._client.close()
        self._http.close()  # the SDK leaves a client that it did not create open

    def __enter__(self) -> Self:
        """Return the client itself."""
        return self

    def __exit__(self, *_exc: object) -> None:
        """Release the connections."""
        self.close()

    def generate_structured[T: BaseModel](
        self, request: StructuredRequest[T]
    ) -> StructuredResult[T]:
        """Ask Gemini once. See ``LLMClient.generate_structured``."""
        started = monotonic()
        answer = self._send(request)
        latency_ms = round((monotonic() - started) * 1000)
        if isinstance(answer, LLMError):
            if answer.error_code in _BLOCKED:
                return _blocked_without_usage(answer.error_code, request, latency_ms=latency_ms)
            # Raised here, outside the handler that caught the SDK error, so that Python
            # cannot attach that error as context.
            raise answer
        return _read_answer(answer, request, latency_ms=latency_ms)

    def _send[T: BaseModel](self, request: StructuredRequest[T]) -> Interaction | LLMError:
        try:
            answer = self._client.interactions.create(
                model=request.model,
                system_instruction=request.instructions,
                input=request.material,
                generation_config={
                    "thinking_level": request.effort,
                    "max_output_tokens": request.max_output_tokens,
                },
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema_": request.output_type.model_json_schema(),
                },
                store=False,
                # Each review sends different code, so the cache would rarely be read. From
                # 2027-01-12 writing to it costs extra, and the answer does not say how much.
                cache_control={"mode": "off"},
                automatic_continuation=False,
            )
        except APIStatusError as exc:
            return _status_error(exc)
        except (APIConnectionError, httpx2.TransportError) as exc:
            if isinstance(exc, _NEVER_SENT) or isinstance(exc.__cause__, _NEVER_SENT):
                return LLMError(FailureKind.UNAVAILABLE, may_be_billed=False)
            return LLMError(FailureKind.NO_ANSWER, may_be_billed=True)
        except APIError:  # an answer that the SDK cannot read
            return LLMError(FailureKind.NO_ANSWER, may_be_billed=True)
        if not _is_readable(answer):
            return LLMError(FailureKind.NO_ANSWER, may_be_billed=True)
        return answer


def _is_readable(answer: object) -> TypeGuard[Interaction]:
    """Check the parts we rely on. The SDK's types promise them, but it does not check.

    Without token counts we cannot tell the cost, so such an answer does not count as one.
    """
    if not isinstance(answer, Interaction) or not isinstance(answer.usage, Usage):
        return False
    usage = answer.usage
    optional = (usage.total_cached_tokens, usage.total_output_tokens, usage.total_thought_tokens)
    return isinstance(usage.total_input_tokens, int) and all(
        isinstance(count, int | None) for count in optional
    )


def _status_error(exc: APIStatusError) -> LLMError:
    """Classify an error answer. Google does not bill any of them.

    https://ai.google.dev/gemini-api/docs/billing, checked 2026-12-12.
    """
    status = exc.status_code or 0
    code = _error_code(exc.body)
    if status in _ACCOUNT_STATUSES or code in _ACCOUNT_CODES:
        kind = FailureKind.ACCOUNT
    elif status == 429:
        kind = FailureKind.RATE_LIMITED
    elif status >= 500:
        kind = FailureKind.UNAVAILABLE
    else:
        kind = FailureKind.BAD_REQUEST
    return LLMError(kind, may_be_billed=False, status_code=status, error_code=code)


def _error_code(body: object) -> str | None:
    error = body.get("error") if isinstance(body, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) and _CODE.fullmatch(code) else None


def _blocked_without_usage[T: BaseModel](
    category: str | None, request: StructuredRequest[T], *, latency_ms: int
) -> StructuredResult[T]:
    """Report a block that arrived as an error answer: free, so without token counts."""
    return StructuredResult(
        outcome=Outcome.REFUSED,
        value=None,
        model=request.model,
        usage=(),
        latency_ms=latency_ms,
        refusal_category=category,
    )


def _read_answer[T: BaseModel](
    answer: Interaction, request: StructuredRequest[T], *, latency_ms: int
) -> StructuredResult[T]:
    value: T | None = None
    category = _block_category(answer.errors)
    # The status comes first: cut-off text can still be valid JSON by accident.
    if category is not None:
        outcome = Outcome.REFUSED
    elif answer.status in _TRUNCATED:
        outcome = Outcome.TRUNCATED
    elif answer.status != "completed":
        outcome = Outcome.INVALID
    else:
        try:
            value = request.output_type.model_validate_json(answer.output_text or "")
            outcome = Outcome.COMPLETED
        except ValidationError:  # not logged: it quotes the answer
            outcome = Outcome.INVALID
    return StructuredResult(
        outcome=outcome,
        value=value,
        model=request.model,
        usage=(_read_usage(answer.usage, request.model),) if answer.usage else (),
        latency_ms=latency_ms,
        request_id=answer.id or None,
        refusal_category=category,
    )


def _block_category(errors: object) -> str | None:
    """Find the reason for a block. The SDK does not check the form of this list either."""
    codes = (getattr(error, "code", None) for error in errors) if isinstance(errors, list) else ()
    return next((code for code in codes if isinstance(code, str) and code in _BLOCKED), None)


def _read_usage(usage: Usage, model: str) -> ModelUsage:
    """Translate the counts. Google counts cached tokens as input, and thinking separately.

    Some blocked answers are free although they report tokens, so this is an upper bound.
    """
    cached = usage.total_cached_tokens or 0
    return ModelUsage(
        model=model,
        input_tokens=(usage.total_input_tokens or 0) - cached,
        output_tokens=(usage.total_output_tokens or 0) + (usage.total_thought_tokens or 0),
        cache_read_tokens=cached,
    )
