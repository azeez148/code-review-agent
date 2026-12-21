"""The interface every AI provider adapter implements.

Responsibility:
    Define, without naming any provider, how to ask a model for structured data and what
    can come back.

Owns:
    ``LLMClient``, its request and result types, and ``LLMError``.

Does not own:
    Any HTTP call (the adapters), prices (``llm.registry``), or retries: a failed call is
    reported once, and the caller decides whether paying again is acceptable.

Boundaries:
    An answer is always a *result*, even one we cannot use, because it costs money and its
    tokens must be recorded. An *error* means that no answer arrived. Neither ever holds
    prompt text, response text (except the validated value) or credentials in a message.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Protocol

from pydantic import BaseModel

Effort = Literal["low", "medium", "high"]


class Outcome(StrEnum):
    """What the provider's answer is worth."""

    COMPLETED = "completed"
    REFUSED = "refused"  # a safety filter or the model declined
    TRUNCATED = "truncated"  # the answer hit the output limit; what arrived is unusable
    INVALID = "invalid"  # finished, but not in the requested format


class FailureKind(StrEnum):
    """Why no answer arrived."""

    RATE_LIMITED = "rate_limited"
    UNAVAILABLE = "unavailable"  # outage, overload, or the provider cannot be reached
    NO_ANSWER = "no_answer"  # the request was sent, then the connection timed out or broke
    ACCOUNT = "account"  # key, permission, unknown model, billing or spend limit
    BAD_REQUEST = "bad_request"  # the provider rejects the request itself


_RETRYABLE = frozenset({FailureKind.RATE_LIMITED, FailureKind.UNAVAILABLE, FailureKind.NO_ANSWER})


class LLMError(Exception):
    """The provider gave no answer.

    Attributes:
        kind: the reason, for deciding what to do and what to tell the user.
        may_be_billed: the provider may have done paid work before the failure. Keep the
            cost reservation, and count a repeat as a second paid call.
        request_id: the provider's ID for support questions; not secret.
    """

    def __init__(
        self,
        kind: FailureKind,
        *,
        may_be_billed: bool,
        status_code: int | None = None,
        error_code: str | None = None,
        request_id: str | None = None,
    ) -> None:
        """Describe the failure using only fixed words, codes and IDs."""
        self.kind = kind
        self.may_be_billed = may_be_billed
        self.status_code = status_code
        self.error_code = error_code
        self.request_id = request_id
        super().__init__(
            f"model call failed: {kind.value} "
            f"(status {status_code}, code {error_code}, request id {request_id})"
        )

    @property
    def retryable(self) -> bool:
        """Whether the same request could succeed later. It may still cost money twice."""
        return self.kind in _RETRYABLE


@dataclass(frozen=True, slots=True)
class StructuredRequest[T: BaseModel]:
    """One question to a model, answered in the form of ``output_type``.

    ``instructions`` are ours and trusted. ``material`` holds untrusted content, such as the
    code under review; keeping the two apart lets the provider rank them differently.

    ``output_type`` is checked as a whole: one value outside its limits makes the entire
    answer ``INVALID``. Put limits that should reject a single item in the caller instead.
    """

    model: str
    instructions: str
    material: str
    output_type: type[T]
    max_output_tokens: int  # includes the model's thinking
    effort: Effort = "medium"


@dataclass(frozen=True, slots=True)
class ModelUsage:
    """The tokens one model used. ``output_tokens`` includes thinking."""

    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass(frozen=True, slots=True)
class StructuredResult[T: BaseModel]:
    """A provider's answer.

    Attributes:
        value: the validated answer; set only when ``outcome`` is ``COMPLETED``.
        model: the model that answered, which can differ from the requested one.
        usage: one entry per model that ran. There are two after a refusal was retried on
            another model, and each has its own price.
        refusal_category: the provider's label for a refusal, if it gave one.
    """

    outcome: Outcome
    value: T | None
    model: str
    usage: tuple[ModelUsage, ...]
    latency_ms: int
    request_id: str | None = None
    refusal_category: str | None = None


class LLMClient(Protocol):
    """A provider. Implementations are safe to share between threads."""

    def generate_structured[T: BaseModel](
        self, request: StructuredRequest[T]
    ) -> StructuredResult[T]:
        """Ask once and return the answer, making at most one paid request.

        Raises:
            LLMError: if no answer arrived.
        """
        ...
