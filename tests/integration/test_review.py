"""Integration tests: the AI review inside a run, with GitHub and the provider faked."""

import json
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from pydantic import BaseModel, SecretStr
from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session, sessionmaker

from review_agent.db.engine import transaction
from review_agent.github.client import GitHubAppClient
from review_agent.llm.client import (
    FailureKind,
    LLMClient,
    LLMError,
    ModelUsage,
    Outcome,
    StructuredRequest,
    StructuredResult,
)
from review_agent.llm.gemini import GeminiClient
from review_agent.llm.registry import selectable_model
from review_agent.review.models import FindingObservation, ModelInvocation
from review_agent.review.prompt import PROMPT_VERSION
from review_agent.review.schema import CandidateFinding, CandidateReview
from review_agent.review.spending import PaidCalls, SpendingLimits
from review_agent.runs import review
from review_agent.runs.models import ReviewRun, ReviewStage
from review_agent.runs.pipeline import (
    ExecutionResult,
    Stage,
    StageFailedError,
    create_stages,
    execute_run,
)
from review_agent.runs.preparation import Preparation
from review_agent.runs.publisher import CheckPublisher
from review_agent.runs.report import describe
from review_agent.runs.review import RETRY_WAITS_S, Reviewer, ReviewSteps
from review_agent.runs.target import RunTargets
from tests.integration.fake_repository import FakeRepository

pytestmark = pytest.mark.integration

MODEL = "claude-opus-5-5"
GEMINI = "gemini-4-hydrogen"
CODE = "average = total / count_of_orders"


def finding(**changes: Any) -> CandidateFinding:
    values: dict[str, Any] = {
        "file": 1,
        "start_line": 1,
        "end_line": 1,
        "quote": CODE,
        "category": "bug",
        "severity": "high",
        "confidence": "high",
        "title": "Division by zero without orders",
        "explanation": "A new shop has no orders yet.",
        "recommendation": "Return 0 for a new shop.",
    }
    return CandidateFinding(**values | changes)


def answer(*findings: CandidateFinding, **changes: Any) -> StructuredResult[Any]:
    values: dict[str, Any] = {
        "outcome": Outcome.COMPLETED,
        "value": CandidateReview(findings=list(findings)),
        "model": MODEL,
        "usage": (ModelUsage(MODEL, input_tokens=1000, output_tokens=500),),
        "latency_ms": 1234,
    }
    return StructuredResult(**(values | changes))


class FakeLLM:
    """Gives the answers in turn, raising those that are errors. ``during`` runs first."""

    def __init__(self, *answers: StructuredResult[Any] | BaseException) -> None:
        """The last answer is repeated."""
        self.answers = list(answers)
        self.requests: list[StructuredRequest[Any]] = []
        self.during: Callable[[], None] = lambda: None

    def generate_structured[T: BaseModel](
        self, request: StructuredRequest[T]
    ) -> StructuredResult[T]:
        self.requests.append(request)
        self.during()
        result = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(result, BaseException):
            raise result
        return result


class Bench:
    """Executes the run with the worker's stages and a fake AI."""

    def __init__(
        self, factory: sessionmaker[Session], client: GitHubAppClient, run_id: int
    ) -> None:
        """Nothing runs yet."""
        self.factory = factory
        self.run_id = run_id
        self.waits: list[float] = []
        self.sleep: Callable[[float], None] = self.waits.append
        self.limits = SpendingLimits(Decimal("1.50"), Decimal(20))
        self.model = MODEL
        self._client = client

    def stages(self, llm: LLMClient) -> tuple[Stage, ...]:
        """As ``create_review_stages`` does, but waiting takes no time."""
        targets = RunTargets(self.factory, {"a/w"})
        publisher = CheckPublisher(self.factory, self._client, targets)
        preparation = Preparation(targets, self._client)
        reviewer = Reviewer(
            PaidCalls(self.factory, llm, self.limits),
            self.model,
            "medium",
            selectable_model(self.model).public_code_only,
        )
        steps = ReviewSteps(
            self.factory,
            preparation,
            reviewer,
            publisher.confirm_wanted,
            sleep=lambda seconds: self.sleep(seconds),
        )
        return create_stages(
            {
                "open_check": publisher.open_check,
                "resolve_config": preparation.resolve_config,
                "primary_review": steps.primary_review,
                "finalize_findings": steps.finalize_findings,
                "publish": lambda run_id: publisher.publish_result(
                    run_id, describe(preparation.result(run_id), steps.result(run_id))
                ),
            }
        )

    def execute(self, llm: LLMClient) -> ExecutionResult:
        return execute_run(self.factory, self.run_id, "w", stages=self.stages(llm))

    def set_run(self, **values: Any) -> None:
        with transaction(self.factory) as session:
            session.execute(update(ReviewRun).values(**values))

    def supersede(self) -> None:
        """What a webhook about a new push does."""
        self.set_run(
            status="superseded", finished_at=func.now(), lease_owner=None, lease_expires_at=None
        )

    def run(self) -> ReviewRun:
        with transaction(self.factory) as session:
            return session.scalars(select(ReviewRun)).one()

    def observations(self) -> list[FindingObservation]:
        with transaction(self.factory) as session:
            query = select(FindingObservation).order_by(FindingObservation.position)
            return list(session.scalars(query))

    def calls(self) -> list[ModelInvocation]:
        with transaction(self.factory) as session:
            return list(session.scalars(select(ModelInvocation).order_by(ModelInvocation.id)))


@pytest.fixture
def bench(
    factory: sessionmaker[Session],
    client: GitHubAppClient,
    run_id: int,
    repository: FakeRepository,
) -> Bench:
    repository.files = {"shop.py": f"{CODE}\n".encode()}
    return Bench(factory, client, run_id)


def test_checked_findings_are_stored_and_shown(bench: Bench, repository: FakeRepository) -> None:
    llm = FakeLLM(answer(finding(quote="invented()", title="Invented"), finding()))

    assert bench.execute(llm) is ExecutionResult.COMPLETED

    assert repository.output["title"] == "1 finding in 1 file"
    assert "Division by zero without orders" in repository.output["summary"]
    assert "Invented" not in repository.output["summary"]
    run = bench.run()
    assert (run.status, run.outcome, run.partial) == ("completed", "reviewed", False)
    assert [(row.title, row.rejected_because) for row in bench.observations()] == [
        ("Division by zero without orders", None),
        ("Invented", "quote_not_found"),
    ]
    (call,) = bench.calls()
    assert (call.status, call.prompt_version) == ("completed", PROMPT_VERSION)
    assert CODE in llm.requests[0].material


def test_neither_quotes_nor_code_are_stored(bench: Bench) -> None:
    bench.execute(FakeLLM(answer(finding())))

    with transaction(bench.factory) as session:
        for table in ("finding_observations", "model_invocations", "review_stages"):
            rows = session.execute(text(f"SELECT t::text FROM {table} t")).scalars().all()  # noqa: S608
            assert rows
            assert CODE not in "".join(rows)


def test_no_findings_is_not_a_pass(bench: Bench, repository: FakeRepository) -> None:
    bench.execute(FakeLLM(answer()))

    assert repository.output["title"] == "No findings in 1 file"
    assert "this is not an approval" in repository.output["summary"]
    assert bench.run().outcome == "reviewed"


def test_a_failure_after_the_call_does_not_pay_twice(
    bench: Bench, repository: FakeRepository
) -> None:
    llm = FakeLLM(answer(finding()), answer(finding(title="Something else")))
    repository.fail_next_publish = True
    with pytest.raises(StageFailedError, match="publish"):
        bench.execute(llm)

    assert bench.execute(llm) is ExecutionResult.COMPLETED

    assert len(llm.requests) == 1
    assert "Division by zero" in repository.output["summary"]
    assert len(bench.observations()) == 1


def test_a_worker_dying_during_the_call_cannot_cause_a_second_bill(
    bench: Bench, repository: FakeRepository
) -> None:
    with pytest.raises(KeyboardInterrupt):
        bench.execute(FakeLLM(KeyboardInterrupt()))
    bench.set_run(lease_expires_at=func.now() - text("interval '1 second'"))
    llm = FakeLLM(answer(finding()))

    assert bench.execute(llm) is ExecutionResult.COMPLETED

    # The first call may have been billed, and two could cost more than the limit.
    assert llm.requests == []
    assert repository.output["title"] == "Not reviewed: spending limit per review"
    assert bench.run().outcome == "not_reviewed"


def test_a_push_that_we_have_not_heard_of_prevents_the_call(
    bench: Bench, repository: FakeRepository
) -> None:
    repository.head = "c" * 40
    llm = FakeLLM(answer(finding()))

    assert bench.execute(llm) is ExecutionResult.STOPPED

    assert (llm.requests, bench.calls()) == ([], [])
    assert bench.run().status == "superseded"


def test_a_run_replaced_while_preparing_does_not_start_a_call(bench: Bench) -> None:
    llm = FakeLLM(answer(finding()))
    stages = list(bench.stages(llm))
    index = next(i for i, stage in enumerate(stages) if stage.name == "primary_review")
    ask = stages[index].execute

    def replaced_meanwhile(run_id: int) -> Any:
        bench.supersede()
        return ask(run_id)

    stages[index] = Stage("primary_review", replaced_meanwhile)
    result = execute_run(bench.factory, bench.run_id, "w", stages=stages)

    assert result is ExecutionResult.LEASE_LOST
    assert llm.requests == []
    assert bench.run().status == "superseded"


def test_a_run_replaced_during_the_call_stores_the_cost_but_no_findings(bench: Bench) -> None:
    llm = FakeLLM(answer(finding()))
    llm.during = bench.supersede

    assert bench.execute(llm) is ExecutionResult.LEASE_LOST

    assert bench.observations() == []
    assert [call.status for call in bench.calls()] == ["completed"]


def test_an_outage_is_waited_out(bench: Bench, repository: FakeRepository) -> None:
    outage = LLMError(FailureKind.UNAVAILABLE, may_be_billed=False)
    llm = FakeLLM(outage, answer(finding()))

    bench.execute(llm)

    assert bench.waits == [RETRY_WAITS_S[0]]
    assert repository.output["title"] == "1 finding in 1 file"


def test_a_push_while_waiting_prevents_the_next_call(
    bench: Bench, repository: FakeRepository
) -> None:
    llm = FakeLLM(LLMError(FailureKind.RATE_LIMITED, may_be_billed=False))

    def push(_seconds: float) -> None:
        repository.head = "c" * 40

    bench.sleep = push

    assert bench.execute(llm) is ExecutionResult.STOPPED
    assert len(llm.requests) == 1


@pytest.mark.parametrize(
    ("response", "title", "calls"),
    [
        (answer(outcome=Outcome.REFUSED, value=None), "the AI declined", 1),
        (answer(outcome=Outcome.TRUNCATED, value=None), "the review became too long", 1),
        (answer(outcome=Outcome.INVALID, value=None), "unusable answer", 1),
        (LLMError(FailureKind.RATE_LIMITED, may_be_billed=False), "the AI is not available", 3),
        (LLMError(FailureKind.UNAVAILABLE, may_be_billed=False), "the AI is not available", 3),
        (LLMError(FailureKind.UNAVAILABLE, may_be_billed=True), "the AI is not available", 1),
        (LLMError(FailureKind.NO_ANSWER, may_be_billed=True), "no answer from the AI", 1),
        (
            LLMError(FailureKind.ACCOUNT, may_be_billed=False),
            "the AI provider did not accept the request",
            1,
        ),
        (
            LLMError(FailureKind.BAD_REQUEST, may_be_billed=False),
            "the AI provider did not accept the request",
            1,
        ),
    ],
)
def test_each_failure_is_explained(
    bench: Bench,
    repository: FakeRepository,
    response: StructuredResult[Any] | LLMError,
    title: str,
    calls: int,
) -> None:
    llm = FakeLLM(response)

    assert bench.execute(llm) is ExecutionResult.COMPLETED

    assert repository.output["title"] == f"Not reviewed: {title}"
    assert "**This code was not reviewed.**" in repository.output["summary"]
    assert "No findings" not in json.dumps(repository.output)
    assert bench.run().outcome == "not_reviewed"
    assert len(llm.requests) == calls


# In our database this repository is private in every test. Only what GitHub says right
# before the call counts.
@pytest.mark.parametrize("is_private", [True, None])
def test_private_code_is_never_sent_to_gemini(
    bench: Bench, repository: FakeRepository, is_private: bool | None
) -> None:
    bench.model, repository.is_private = GEMINI, is_private
    llm = FakeLLM(answer(finding()))

    assert bench.execute(llm) is ExecutionResult.COMPLETED

    assert (llm.requests, bench.calls()) == ([], [])
    assert repository.output["title"] == "Not reviewed: this repository is private"
    assert "**This code was not reviewed.**" in repository.output["summary"]
    assert "may only receive code from public" in repository.output["summary"]
    assert bench.run().outcome == "not_reviewed"


def test_a_repository_that_becomes_private_while_waiting_is_not_sent_again(
    bench: Bench, repository: FakeRepository
) -> None:
    bench.model = GEMINI
    llm = FakeLLM(LLMError(FailureKind.RATE_LIMITED, may_be_billed=False))

    def make_private(_seconds: float) -> None:
        repository.is_private = True

    bench.sleep = make_private

    assert bench.execute(llm) is ExecutionResult.COMPLETED

    assert len(llm.requests) == 1
    assert repository.output["title"] == "Not reviewed: this repository is private"


def test_private_code_may_go_to_claude(bench: Bench, repository: FakeRepository) -> None:
    repository.is_private = True
    llm = FakeLLM(answer(finding()))

    bench.execute(llm)

    assert len(llm.requests) == 1
    assert repository.output["title"] == "1 finding in 1 file"


def test_gemini_reviews_public_code(bench: Bench, repository: FakeRepository) -> None:
    """With the real adapter: only the network is replaced."""
    requests: list[httpx2.Request] = []

    def google(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        review = CandidateReview(findings=[finding()])
        text = {"type": "text", "text": review.model_dump_json()}
        return httpx2.Response(
            200,
            json={
                "id": "v1_abc",
                "created": "2026-12-13T10:00:00Z",
                "updated": "2026-12-13T10:00:05Z",
                "status": "completed",
                "model": GEMINI,
                "steps": [{"type": "model_output", "content": [text]}],
                "usage": {
                    "total_input_tokens": 1_000,
                    "total_cached_tokens": 0,
                    "total_output_tokens": 200,
                    "total_thought_tokens": 300,
                },
            },
        )

    bench.model = GEMINI
    http = httpx2.Client(transport=httpx2.MockTransport(google))

    with GeminiClient(SecretStr("AQ." + "test"), http_client=http) as gemini:
        assert bench.execute(gemini) is ExecutionResult.COMPLETED

    (request,) = requests
    assert request.url.host == "generativelanguage.googleapis.com"
    assert CODE in json.loads(request.content)["input"]
    assert repository.output["title"] == "1 finding in 1 file"
    assert GEMINI in repository.output["summary"]
    (call,) = bench.calls()
    assert (call.model, call.status) == (GEMINI, "completed")
    assert call.cost_usd == Decimal("0.00525")  # 1,000 in at $1.50, 500 out at $7.50


def test_the_monthly_limit_is_explained(bench: Bench, repository: FakeRepository) -> None:
    bench.limits = SpendingLimits(Decimal("1.50"), Decimal("0.10"))
    llm = FakeLLM(answer())

    bench.execute(llm)

    assert llm.requests == []
    assert repository.output["title"] == "Not reviewed: monthly spending limit"


@pytest.mark.parametrize(
    ("settings", "files", "title"),
    [
        (b"version: 1\nenabled: false\n", {"a.py": b"x = 1\n"}, "reviews are switched off"),
        (None, {"README.md": b"# Hello\n"}, "no code to review"),
    ],
)
def test_nothing_is_paid_without_code(
    bench: Bench,
    repository: FakeRepository,
    settings: bytes | None,
    files: dict[str, bytes],
    title: str,
) -> None:
    repository.settings, repository.files = settings, files
    llm = FakeLLM(answer())

    bench.execute(llm)

    assert llm.requests == []
    assert repository.output["title"] == f"Not reviewed: {title}"


def test_a_partly_covered_change_is_marked(bench: Bench, repository: FakeRepository) -> None:
    repository.files["submodule.py"] = b"Subproject commit 0\n"

    bench.execute(FakeLLM(answer()))

    assert bench.run().partial
    assert repository.output["title"] == "No findings in 1 file (incomplete)"


def test_text_that_postgresql_refuses_is_stored_anyway(bench: Bench) -> None:
    bench.execute(FakeLLM(answer(finding(title="Zero \0 and half \ud800 pair"))))

    assert bench.observations()[0].title == "Zero � and half ? pair"


def test_an_error_while_storing_does_not_leak_the_finding(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(review, "_storable", str)  # so that PostgreSQL refuses the text

    with pytest.raises(StageFailedError) as excinfo:
        bench.execute(FakeLLM(answer(finding(title="customer code \0"))))

    assert excinfo.value.__context__ is None
    assert "customer" not in str(excinfo.value)
    with transaction(bench.factory) as session:
        stage = session.scalars(
            select(ReviewStage).where(ReviewStage.name == "primary_review")
        ).one()
        assert stage.status == "failed"
