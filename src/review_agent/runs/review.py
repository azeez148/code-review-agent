"""Let an AI review a prepared run, and keep what it found.

Responsibility:
    Decide whether to make the paid call, make it at the right moment, and store the checked
    findings. Give every way of ending without an answer its own name. Keep private code away
    from an AI that may only see public code.

Owns:
    The stages ``primary_review`` and ``finalize_findings``, ``ReviewStatus``, and when a
    failed call is repeated.

Does not own:
    The question and the checks (``review``), the spending limits (``review.spending``),
    collecting the code (``runs.preparation``), or wording (``runs.report``).

Boundaries:
    Findings are stored in the same transaction as the checkpoint of ``primary_review``. A
    model answers differently each time, so whatever comes later, also after a crash, reads
    the stored findings and never asks again.
"""

import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from review_agent.context.builder import ReviewContext
from review_agent.db.engine import transaction
from review_agent.llm.client import Effort, FailureKind, LLMError, Outcome, StructuredResult
from review_agent.log import get_logger
from review_agent.review.models import FindingObservation
from review_agent.review.prompt import PROMPT_VERSION, build_request
from review_agent.review.schema import CandidateReview, Category, Confidence, Severity
from review_agent.review.spending import PaidCalls, SpendingLimitError
from review_agent.review.validation import CheckedReview, Finding, RejectReason, check_review
from review_agent.runs.models import ReviewStage
from review_agent.runs.pipeline import StageResult
from review_agent.runs.preparation import Preparation
from review_agent.runs.publisher import WantedRun
from review_agent.runs.states import RunOutcome

# Waiting times before repeating a call that cost nothing. Rate limits are per minute.
RETRY_WAITS_S: Final = (15.0, 45.0)

_log = get_logger(__name__)


class ReviewStatus(StrEnum):
    """Whether an AI reviewed the code, and if not, why not. Stored in the checkpoint."""

    REVIEWED = "reviewed"
    SWITCHED_OFF = "switched_off"  # by the repository's settings
    NO_CODE = "no_code"  # nothing in the change can be reviewed
    NOT_CONFIGURED = "not_configured"  # this installation has no API key
    PRIVATE_CODE = "private_code"  # the configured AI may only see public code
    RUN_LIMIT = "run_limit"
    MONTH_LIMIT = "month_limit"
    REFUSED = "refused"
    CUT_OFF = "cut_off"  # the answer was longer than allowed
    UNUSABLE = "unusable"  # the answer does not have the form we asked for
    UNAVAILABLE = "unavailable"  # outage or rate limit, also after waiting
    NO_ANSWER = "no_answer"  # sent, perhaps paid, but nothing came back
    REJECTED = "rejected"  # wrong key, used-up quota or balance, or a request it can't accept


_WITHOUT_VALUE: Final = {
    Outcome.COMPLETED: ReviewStatus.UNUSABLE,  # can't happen: it always has a value
    Outcome.REFUSED: ReviewStatus.REFUSED,
    Outcome.TRUNCATED: ReviewStatus.CUT_OFF,
    Outcome.INVALID: ReviewStatus.UNUSABLE,
}
_WITHOUT_ANSWER: Final = {
    FailureKind.RATE_LIMITED: ReviewStatus.UNAVAILABLE,
    FailureKind.UNAVAILABLE: ReviewStatus.UNAVAILABLE,
    FailureKind.NO_ANSWER: ReviewStatus.NO_ANSWER,
    FailureKind.ACCOUNT: ReviewStatus.REJECTED,
    FailureKind.BAD_REQUEST: ReviewStatus.REJECTED,
}
_LIMITS: Final = {"run": ReviewStatus.RUN_LIMIT, "month": ReviewStatus.MONTH_LIMIT}


@dataclass(frozen=True, slots=True)
class Reviewer:
    """The AI to ask. ``calls`` is the only way to reach it, so the limits always apply."""

    calls: PaidCalls
    model: str
    effort: Effort
    public_code_only: bool


@dataclass(frozen=True, slots=True)
class ReviewResult:
    """What the check reports. ``findings`` are the accepted ones, most serious first.

    ``model`` is the one that answered; it is ``None`` if the code was not reviewed.
    """

    status: ReviewStatus
    model: str | None = None
    findings: tuple[Finding, ...] = ()


class ReviewSteps:
    """The AI stages of one execution. Holds no findings: they are read from the database."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        preparation: Preparation,
        reviewer: Reviewer | None,
        confirm_wanted: Callable[[int], WantedRun],
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Set up the stages; nothing is asked yet.

        Args:
            session_factory: For reading the stored findings.
            preparation: The workspace of the same execution.
            reviewer: ``None`` if AI review is not configured.
            confirm_wanted: Asks GitHub about the run right now, and raises ``StopRunError``
                if nobody needs the result any more.
            sleep: Replaced in tests.
        """
        self._session_factory = session_factory
        self._preparation = preparation
        self._reviewer = reviewer
        self._confirm_wanted = confirm_wanted
        self._sleep = sleep

    def primary_review(self, run_id: int) -> StageResult | dict[str, Any]:
        """Stage: ask the AI, check its findings, and hand them over for storing."""
        prepared = self._preparation.result(run_id)
        if prepared.scope is None or prepared.context is None:
            return _not_reviewed(ReviewStatus.SWITCHED_OFF)
        if not prepared.context.files:
            return _not_reviewed(ReviewStatus.NO_CODE)
        if self._reviewer is None:
            return _not_reviewed(ReviewStatus.NOT_CONFIGURED)

        answer = self._ask(self._reviewer, run_id, prepared.context)
        if isinstance(answer, ReviewStatus):
            return _not_reviewed(answer)
        if answer.value is None:
            return _not_reviewed(_WITHOUT_VALUE[answer.outcome])
        checked = check_review(answer.value, prepared.scope.files, prepared.context)
        return StageResult(
            {
                "status": ReviewStatus.REVIEWED,
                "model": answer.model,
                "accepted": len(checked.accepted),
                "rejected": dict(Counter(item.reason.value for item in checked.rejected)),
            },
            save=partial(_store, run_id, checked),
        )

    def finalize_findings(self, run_id: int) -> dict[str, Any]:
        """Stage: say what the run came to. The pipeline copies this to the run."""
        prepared = self._preparation.result(run_id)
        reviewed = self.result(run_id).status is ReviewStatus.REVIEWED
        return {
            "outcome": RunOutcome.REVIEWED if reviewed else RunOutcome.NOT_REVIEWED,
            "partial": any(
                part is not None and part.is_partial for part in (prepared.scope, prepared.context)
            ),
        }

    def result(self, run_id: int) -> ReviewResult:
        """Read what ``primary_review`` stored, in this or an earlier execution."""
        with transaction(self._session_factory) as session:
            summary = session.scalars(
                select(ReviewStage.summary).where(
                    ReviewStage.run_id == run_id, ReviewStage.name == "primary_review"
                )
            ).one()
            # A run that started before this stage was real has no status.
            status = ReviewStatus((summary or {}).get("status", ReviewStatus.NOT_CONFIGURED))
            if summary is None or status is not ReviewStatus.REVIEWED:
                return ReviewResult(status)
            rows = session.scalars(
                select(FindingObservation)
                .where(
                    FindingObservation.run_id == run_id,
                    FindingObservation.rejected_because.is_(None),
                )
                .order_by(FindingObservation.position)
            )
            return ReviewResult(status, summary["model"], tuple(map(_to_finding, rows)))

    def _ask(
        self, reviewer: Reviewer, run_id: int, context: ReviewContext
    ) -> StructuredResult[CandidateReview] | ReviewStatus:
        """Make the call, or say why there is no answer."""
        request = build_request(context, model=reviewer.model, effort=reviewer.effort)
        for wait in (*RETRY_WAITS_S, None):
            # As late as possible: preparing takes seconds and waiting a minute, and a push
            # in the meantime makes the answer worthless. The repository can also have become
            # private by now.
            wanted = self._confirm_wanted(run_id)
            if reviewer.public_code_only and wanted.is_private:
                return ReviewStatus.PRIVATE_CODE
            try:
                return reviewer.calls.ask(run_id, request, prompt_version=PROMPT_VERSION)
            except SpendingLimitError as exc:
                return _LIMITS[exc.limit]
            except LLMError as exc:
                # Its message has only fixed words, codes and IDs.
                _log.warning("ai_call_failed", run_id=run_id, kind=exc.kind.value, error=str(exc))
                # Never repeat a call that may have been paid: the next push is soon enough.
                if wait is None or not exc.retryable or exc.may_be_billed:
                    return _WITHOUT_ANSWER[exc.kind]
            self._sleep(wait)
        raise AssertionError  # unreachable: the last round always returns


def _not_reviewed(status: ReviewStatus) -> dict[str, Any]:
    return {"status": status}


def _store(run_id: int, checked: CheckedReview, session: Session) -> None:
    findings: list[tuple[Finding, RejectReason | None]] = [(f, None) for f in checked.accepted]
    findings += [(item.finding, item.reason) for item in checked.rejected]
    session.add_all(
        FindingObservation(
            run_id=run_id,
            position=position,
            rejected_because=reason,
            path=_storable(finding.path),
            start_line=finding.start_line,
            end_line=finding.end_line,
            category=finding.category,
            severity=finding.severity,
            confidence=finding.confidence,
            title=_storable(finding.title),
            explanation=_storable(finding.explanation),
            recommendation=_storable(finding.recommendation),
        )
        for position, (finding, reason) in enumerate(findings)
    )


def _storable(text: str) -> str:
    """Replace what PostgreSQL refuses: NUL, and halves of UTF-16 pairs.

    Both can arrive in JSON. One of them would make storing fail, after the call was paid.
    """
    return text.replace("\0", "\N{REPLACEMENT CHARACTER}").encode("utf-8", "replace").decode()


def _to_finding(row: FindingObservation) -> Finding:
    return Finding(
        path=row.path,
        start_line=row.start_line,
        end_line=row.end_line,
        category=Category(row.category),
        severity=Severity(row.severity),
        confidence=Confidence(row.confidence),
        title=row.title,
        explanation=row.explanation,
        recommendation=row.recommendation,
    )
