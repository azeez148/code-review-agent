"""Paid model calls, kept within spending limits.

Responsibility:
    Make sure that every paid call is recorded, and that none starts if its worst case would
    pass the limit for its run or for the month.

Owns:
    Reserving money before a call, correcting the amount after it, and the limits.

Does not own:
    Prices (``llm.registry``), the call itself (``llm``), or what a refused call means for
    the run and the check (Phase 5a Task 4).

Boundaries:
    The only way the application may call an ``LLMClient``. The reservation is committed
    before the call: if the worker dies during it, the money counts as spent. No transaction
    is open during the call, which can take minutes.
"""

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, Literal

from pydantic import BaseModel
from sqlalchemy import ColumnElement, func, select, update
from sqlalchemy.orm import Session, sessionmaker

from review_agent.context.builder import estimate_tokens
from review_agent.db.engine import transaction
from review_agent.llm.client import LLMClient, LLMError, StructuredRequest, StructuredResult
from review_agent.llm.registry import cost_usd, worst_case_usd
from review_agent.log import get_logger
from review_agent.review.models import InvocationStatus, ModelInvocation

# Any fixed number works, as long as nothing else in this database uses it.
_LOCK_KEY: Final = 5_028_001
# The provider adds its own instructions about the answer format. Their size is not
# published; this is a generous guess.
_PROVIDER_OVERHEAD_TOKENS: Final = 1_000

_log = get_logger(__name__)


class SpendingLimitError(Exception):
    """The call was not made: its worst case would pass a limit. Nothing was spent."""

    def __init__(self, limit: Literal["run", "month"]) -> None:
        """Name the limit, so that the check can say which one was reached."""
        self.limit = limit
        super().__init__(f"the spending limit per {limit} would be passed")


@dataclass(frozen=True, slots=True)
class SpendingLimits:
    """The most that may be spent, in US dollars."""

    run_usd: Decimal
    month_usd: Decimal  # all repositories together, per calendar month (UTC)


class PaidCalls:
    """Makes model calls within the limits. Safe to share between threads."""

    def __init__(
        self, session_factory: sessionmaker[Session], llm: LLMClient, limits: SpendingLimits
    ) -> None:
        """Wrap ``llm``; nothing else should hold a reference to it."""
        self._session_factory = session_factory
        self._llm = llm
        self._limits = limits

    def ask[T: BaseModel](
        self, run_id: int, request: StructuredRequest[T], *, prompt_version: str
    ) -> StructuredResult[T]:
        """Reserve the worst-case cost, make the call, then record what it really cost.

        Raises:
            SpendingLimitError: if the worst case does not fit; no call was made.
            LLMError: if no answer arrived. If the provider may have billed it, the
                reservation stays and counts against the next call.
        """
        estimated_input = _estimate_input(request)
        reserved = worst_case_usd(
            request.model,
            input_tokens=estimated_input,
            max_output_tokens=request.max_output_tokens,
        )
        invocation_id = self._reserve(
            ModelInvocation(
                run_id=run_id,
                model=request.model,
                prompt_version=prompt_version,
                estimated_input_tokens=estimated_input,
                reserved_usd=reserved,
                cost_usd=reserved,
            )
        )
        # Any other exception, such as the worker's time limit, can strike after the request
        # was sent. The reservation then stays, which is the safe side.
        try:
            result = self._llm.generate_structured(request)
        except LLMError as exc:
            self._settle_failure(invocation_id, exc)
            raise
        self._settle(invocation_id, result, reserved)
        return result

    def _reserve(self, invocation: ModelInvocation) -> int:
        with transaction(self._session_factory) as session:
            # Without the lock, two workers could both read the same total, both see room for
            # one more call, and together pass the limit. It must be taken before reading:
            # each statement sees only what was committed when that statement started.
            # PostgreSQL releases it when the transaction ends.
            session.execute(select(func.pg_advisory_xact_lock(_LOCK_KEY)))
            spent_by_run = _total(session, ModelInvocation.run_id == invocation.run_id)
            if spent_by_run + invocation.reserved_usd > self._limits.run_usd:
                raise SpendingLimitError("run")
            spent_this_month = _total(
                session,
                ModelInvocation.created_at >= func.date_trunc("month", func.now(), "UTC"),
            )
            if spent_this_month + invocation.reserved_usd > self._limits.month_usd:
                _log.warning("monthly_ai_limit_reached", spent_usd=str(spent_this_month))
                raise SpendingLimitError("month")
            session.add(invocation)
            session.flush()
            return invocation.id

    def _settle(self, invocation_id: int, result: StructuredResult[Any], reserved: Decimal) -> None:
        cost = cost_usd(result.usage)
        if cost > reserved:
            # Only possible if the token estimate was too low. The limits still see the real
            # amount from now on.
            _log.warning("ai_cost_above_reservation", cost_usd=str(cost), reserved=str(reserved))
        self._close(
            invocation_id,
            status=result.outcome,
            reason=result.refusal_category,
            answered_by=result.model,
            cost_usd=cost,
            input_tokens=sum(u.input_tokens for u in result.usage),
            output_tokens=sum(u.output_tokens for u in result.usage),
            cache_read_tokens=sum(u.cache_read_tokens for u in result.usage),
            cache_write_tokens=sum(u.cache_write_tokens for u in result.usage),
            latency_ms=result.latency_ms,
            provider_request_id=result.request_id,
        )

    def _settle_failure(self, invocation_id: int, error: LLMError) -> None:
        values: dict[str, Any] = {} if error.may_be_billed else {"cost_usd": Decimal(0)}
        self._close(
            invocation_id,
            status=InvocationStatus.FAILED,
            reason=error.kind,
            provider_request_id=error.request_id,
            **values,
        )

    def _close(self, invocation_id: int, **values: Any) -> None:
        with transaction(self._session_factory) as session:
            session.execute(
                update(ModelInvocation)
                .where(ModelInvocation.id == invocation_id)
                .values(finished_at=func.now(), **values)
            )


def _total(session: Session, condition: ColumnElement[bool]) -> Decimal:
    total = session.scalar(select(func.sum(ModelInvocation.cost_usd)).where(condition))
    return total if total is not None else Decimal(0)


def _estimate_input(request: StructuredRequest[Any]) -> int:
    """Estimate everything that is billed as input: our text, the code, and the format."""
    schema = json.dumps(request.output_type.model_json_schema())
    texts = (request.instructions, request.material, schema)
    return sum(map(estimate_tokens, texts)) + _PROVIDER_OVERHEAD_TOKENS
