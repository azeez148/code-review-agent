"""Integration tests: spending limits on real PostgreSQL, with a fake provider."""

import contextlib
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from typing import Any

import pytest
from dramatiq.middleware import TimeLimitExceeded
from pydantic import BaseModel
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from review_agent.db.engine import transaction
from review_agent.llm.client import (
    FailureKind,
    LLMError,
    ModelUsage,
    Outcome,
    StructuredRequest,
    StructuredResult,
)
from review_agent.llm.registry import worst_case_usd
from review_agent.review.models import ModelInvocation
from review_agent.review.spending import PaidCalls, SpendingLimitError, SpendingLimits
from review_agent.runs.models import ReviewRun

pytestmark = pytest.mark.integration

MODEL = "claude-opus-5-5"
ONE_UNIT = Decimal("0.00000001")  # the smallest amount the database stores
Factory = sessionmaker[Session]


class Answer(BaseModel):
    title: str


REQUEST = StructuredRequest(
    model=MODEL,
    instructions="Review this.",
    material="secret_business_logic()",
    output_type=Answer,
    max_output_tokens=10_000,
)


def result(**overrides: Any) -> StructuredResult[Any]:
    values: dict[str, Any] = {
        "outcome": Outcome.COMPLETED,
        "value": Answer(title="t"),
        "model": MODEL,
        "usage": (ModelUsage(MODEL, input_tokens=1000, output_tokens=500),),
        "latency_ms": 1234,
        "request_id": "req_1",
    }
    return StructuredResult(**(values | overrides))


class FakeLLM:
    """Runs ``behaviour`` for each call and counts the calls."""

    def __init__(self, behaviour: Callable[[], StructuredResult[Any]] = result) -> None:  # noqa: D107
        self.calls = 0
        self._behaviour = behaviour
        self._lock = threading.Lock()

    def generate_structured[T: BaseModel](
        self, _request: StructuredRequest[T], /
    ) -> StructuredResult[T]:
        with self._lock:
            self.calls += 1
        return self._behaviour()


def paid_calls(factory: Factory, llm: Any, *, run: object = 100, month: object = 100) -> PaidCalls:
    return PaidCalls(factory, llm, SpendingLimits(Decimal(str(run)), Decimal(str(month))))


def ask(calls: PaidCalls, run_id: int) -> StructuredResult[Answer]:
    return calls.ask(run_id, REQUEST, prompt_version="v1")


def failing(error: BaseException) -> FakeLLM:
    def behaviour() -> StructuredResult[Any]:
        raise error

    return FakeLLM(behaviour)


def only_row(factory: Factory) -> ModelInvocation:
    with transaction(factory) as session:
        return session.scalars(select(ModelInvocation)).one()


def total_cost(factory: Factory) -> Decimal:
    with transaction(factory) as session:
        return session.scalar(select(func.sum(ModelInvocation.cost_usd))) or Decimal(0)


def another_run(factory: Factory, run_id: int) -> int:
    """Finish the run and add a second one for the same pull request."""
    with transaction(factory) as session:
        first = session.get_one(ReviewRun, run_id)
        session.execute(update(ReviewRun).values(status="cancelled", finished_at=func.now()))
        second = ReviewRun(
            pull_request_id=first.pull_request_id,
            head_sha=first.head_sha,
            base_sha=first.base_sha,
            trigger="pull_request",
            idempotency_key="second",
        )
        session.add(second)
        session.flush()
        return second.id


@pytest.fixture
def worst_case(factory: Factory, run_id: int) -> Decimal:
    """The reservation for ``REQUEST``, found by making one call and removing its row."""
    ask(paid_calls(factory, FakeLLM()), run_id)
    reserved = only_row(factory).reserved_usd
    with transaction(factory) as session:
        session.execute(text("DELETE FROM model_invocations"))
    return reserved


def test_a_call_is_recorded_with_its_real_cost(factory: Factory, run_id: int) -> None:
    answer = ask(paid_calls(factory, FakeLLM()), run_id)

    row = only_row(factory)
    assert answer.value == Answer(title="t")
    assert row.status == "completed"
    assert row.cost_usd == Decimal("0.014")  # 1000 x $4 + 500 x $20, per million
    assert row.reserved_usd > row.cost_usd
    assert (row.input_tokens, row.output_tokens, row.latency_ms) == (1000, 500, 1234)
    assert (row.model, row.prompt_version, row.provider_request_id) == (MODEL, "v1", "req_1")
    assert row.finished_at is not None


def test_the_worst_case_is_committed_before_the_call(factory: Factory, run_id: int) -> None:
    seen: list[ModelInvocation] = []

    def look() -> StructuredResult[Any]:
        seen.append(only_row(factory))  # another connection: sees committed rows only
        return result()

    ask(paid_calls(factory, FakeLLM(look)), run_id)

    (row,) = seen
    assert row.status == "reserved"
    assert row.cost_usd == worst_case_usd(
        MODEL, input_tokens=row.estimated_input_tokens, max_output_tokens=10_000
    )


def test_both_models_count_after_a_fallback(factory: Factory, run_id: int) -> None:
    fallback = "claude-opus-4-8"
    usage = (ModelUsage(MODEL, 1000, 0), ModelUsage(fallback, 1000, 100, 11, 20))

    ask(paid_calls(factory, FakeLLM(lambda: result(model=fallback, usage=usage))), run_id)

    row = only_row(factory)
    assert (row.model, row.answered_by) == (MODEL, fallback)
    assert (row.input_tokens, row.output_tokens) == (2000, 100)
    assert (row.cache_read_tokens, row.cache_write_tokens) == (11, 20)
    # No decimal is lost: 1000 x $4, then 1000 x $5 + 100 x $25 + 11 x $0.50 + 20 x $6.25.
    assert row.cost_usd == Decimal("0.0116305")


@pytest.mark.parametrize("outcome", list(Outcome))
def test_every_kind_of_answer_can_be_stored(
    factory: Factory, run_id: int, outcome: Outcome
) -> None:
    llm = FakeLLM(lambda: result(outcome=outcome, refusal_category="cyber"))

    ask(paid_calls(factory, llm), run_id)

    row = only_row(factory)
    assert (row.status, row.reason) == (outcome, "cyber")
    assert row.cost_usd > 0


# --- failures -----------------------------------------------------------------------------


@pytest.mark.parametrize("kind", list(FailureKind))
def test_a_failure_that_cannot_be_billed_frees_the_reservation(
    factory: Factory, run_id: int, kind: FailureKind
) -> None:
    llm = failing(LLMError(kind, may_be_billed=False, request_id="req_9"))

    with pytest.raises(LLMError):
        ask(paid_calls(factory, llm), run_id)

    row = only_row(factory)
    assert (row.status, row.reason) == ("failed", kind.value)
    assert row.cost_usd == 0
    assert row.provider_request_id == "req_9"


def test_a_failure_that_may_be_billed_keeps_the_reservation(factory: Factory, run_id: int) -> None:
    llm = failing(LLMError(FailureKind.NO_ANSWER, may_be_billed=True))

    with pytest.raises(LLMError):
        ask(paid_calls(factory, llm), run_id)

    row = only_row(factory)
    assert row.status == "failed"
    assert row.cost_usd == row.reserved_usd > 0


@pytest.mark.parametrize("crash", [TimeLimitExceeded(), SystemExit(), RuntimeError()])
def test_a_crash_during_the_call_counts_against_the_next_one(
    factory: Factory, run_id: int, crash: BaseException
) -> None:
    with pytest.raises(type(crash)):
        ask(paid_calls(factory, failing(crash)), run_id)
    row = only_row(factory)
    assert row.status == "reserved"

    llm = FakeLLM()
    room_for_almost_two = row.reserved_usd * 2 - ONE_UNIT
    with pytest.raises(SpendingLimitError):
        ask(paid_calls(factory, llm, run=room_for_almost_two), run_id)

    assert llm.calls == 0


# --- limits -------------------------------------------------------------------------------


def test_a_call_that_exactly_fits_is_made(
    factory: Factory, run_id: int, worst_case: Decimal
) -> None:
    llm = FakeLLM()

    ask(paid_calls(factory, llm, run=worst_case, month=worst_case), run_id)

    assert llm.calls == 1


@pytest.mark.parametrize("limit", ["run", "month"])
def test_a_call_that_would_pass_a_limit_is_not_made(
    factory: Factory, run_id: int, worst_case: Decimal, limit: str
) -> None:
    llm = FakeLLM()
    limits = {limit: worst_case - ONE_UNIT}

    with pytest.raises(SpendingLimitError) as excinfo:
        ask(paid_calls(factory, llm, **limits), run_id)

    assert excinfo.value.limit == limit
    assert llm.calls == 0
    assert total_cost(factory) == 0


def test_other_runs_count_for_the_month_but_not_for_the_run(
    factory: Factory, run_id: int, worst_case: Decimal
) -> None:
    ask(paid_calls(factory, FakeLLM()), run_id)
    second = another_run(factory, run_id)

    with pytest.raises(SpendingLimitError, match="month"):
        ask(paid_calls(factory, FakeLLM(), month=worst_case), second)
    ask(paid_calls(factory, FakeLLM(), run=worst_case), second)


@pytest.mark.parametrize(
    ("made_at", "calls"),
    [
        ("date_trunc('month', now(), 'UTC') - interval '1 second'", 1),
        ("date_trunc('month', now(), 'UTC')", 0),
    ],
)
def test_the_month_starts_at_midnight_utc(
    factory: Factory, run_id: int, worst_case: Decimal, made_at: str, calls: int
) -> None:
    ask(paid_calls(factory, FakeLLM()), run_id)
    with transaction(factory) as session:
        session.execute(update(ModelInvocation).values(created_at=text(made_at)))
    llm = FakeLLM()

    with contextlib.suppress(SpendingLimitError):
        ask(paid_calls(factory, llm, month=worst_case), run_id)

    assert llm.calls == calls


def test_workers_that_reserve_at_the_same_time_cannot_pass_the_limit(
    factory: Factory, run_id: int, worst_case: Decimal
) -> None:
    workers = 8
    limit = worst_case * 2  # room for two calls
    start = threading.Barrier(workers)
    refused = threading.Semaphore(0)
    finish = threading.Event()

    def slow() -> StructuredResult[Any]:
        assert finish.wait(60)  # keep the reservations open until everyone has tried
        return result()

    llm = FakeLLM(slow)
    calls = paid_calls(factory, llm, month=limit)

    def work(_worker: int) -> bool:
        start.wait(30)
        try:
            ask(calls, run_id)
        except SpendingLimitError:
            refused.release()
            return False
        return True

    with ThreadPoolExecutor(workers) as pool:
        futures = [pool.submit(work, n) for n in range(workers)]
        try:
            for _ in range(workers - 2):
                assert refused.acquire(timeout=20), "more calls were allowed than fit"
            assert total_cost(factory) == limit
        finally:
            finish.set()
        made = sum(future.result() for future in futures)

    assert made == llm.calls == 2


def test_waiting_for_an_answer_holds_no_lock(factory: Factory, run_id: int) -> None:
    def another_call_meanwhile() -> StructuredResult[Any]:
        ask(paid_calls(factory, FakeLLM()), run_id)  # would block if a lock were held
        return result()

    ask(paid_calls(factory, FakeLLM(another_call_meanwhile)), run_id)


def test_a_cost_above_the_reservation_is_recorded_in_full(factory: Factory, run_id: int) -> None:
    usage = (ModelUsage(MODEL, input_tokens=1_000_000, output_tokens=0),)

    ask(paid_calls(factory, FakeLLM(lambda: result(usage=usage))), run_id)

    row = only_row(factory)
    assert row.cost_usd == Decimal(4) > row.reserved_usd


# --- what is stored -----------------------------------------------------------------------


def test_neither_code_nor_prompts_are_stored(factory: Factory, run_id: int) -> None:
    ask(paid_calls(factory, FakeLLM()), run_id)

    with transaction(factory) as session:
        stored = session.scalar(text("SELECT row_to_json(m)::text FROM model_invocations m"))
    assert "secret_business_logic" not in stored
    assert "Review this" not in stored


def test_a_settled_call_must_have_an_end(factory: Factory, run_id: int) -> None:
    ask(paid_calls(factory, FakeLLM()), run_id)

    with (
        pytest.raises(IntegrityError, match="finished_when_settled"),
        transaction(factory) as session,
    ):
        session.execute(update(ModelInvocation).values(finished_at=None))
