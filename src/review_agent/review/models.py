"""ORM models for paid model calls and for what the model found.

Responsibility:
    Keep one row per call: the basis for spending limits, and the history of what reviews
    cost. Keep one row per finding, believed or not.

Owns:
    The ``model_invocations`` and ``finding_observations`` tables.

Does not own:
    The limits or when a call is recorded (``review.spending``), which findings are
    believed (``review.validation``), or when they are stored (``runs.review``).

Boundaries:
    Calls hold numbers, fixed codes and IDs only. Findings hold the model's cleaned text,
    which can mention short pieces of code, but never its quote of the code or a prompt.
"""

from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from review_agent.db.base import Base, IdMixin, sql_in
from review_agent.llm.client import Outcome
from review_agent.review.schema import Category, Confidence, Severity
from review_agent.review.validation import RejectReason


class InvocationStatus(StrEnum):
    """States of a call that are not an answer; answers use ``Outcome``."""

    RESERVED = "reserved"  # in progress, or the worker died during the call
    FAILED = "failed"  # no answer arrived


# Eight decimals: the cheapest single token costs 0.0000001 dollars.
_USD = Numeric(12, 8)


class ModelInvocation(IdMixin, Base):
    """One paid call to a model.

    ``cost_usd`` is what counts towards the limits. It starts as the reserved amount and
    becomes the real cost once that is known, so adding up the column is always correct,
    also while calls are running or after a crash.
    """

    __tablename__ = "model_invocations"
    __table_args__ = (
        CheckConstraint(sql_in("status", [*InvocationStatus, *Outcome]), name="status_valid"),
        CheckConstraint(
            "(status = 'reserved') = (finished_at IS NULL)", name="finished_when_settled"
        ),
        CheckConstraint("reserved_usd >= 0 AND cost_usd >= 0", name="amounts_non_negative"),
    )

    run_id: Mapped[int] = mapped_column(
        ForeignKey("review_runs.id", ondelete="RESTRICT"), index=True
    )
    status: Mapped[str] = mapped_column(String(16), server_default=InvocationStatus.RESERVED.value)
    # The failure kind or the refusal category: both are fixed codes, never free text.
    reason: Mapped[str | None] = mapped_column(String(64))
    model: Mapped[str] = mapped_column(String(64))
    answered_by: Mapped[str | None] = mapped_column(String(64))  # differs after a fallback
    prompt_version: Mapped[str] = mapped_column(String(32))
    reserved_usd: Mapped[Decimal] = mapped_column(_USD)
    cost_usd: Mapped[Decimal] = mapped_column(_USD)
    estimated_input_tokens: Mapped[int] = mapped_column(Integer)
    # Totals over all models that ran. Null until an answer arrives.
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)  # includes thinking
    cache_read_tokens: Mapped[int | None] = mapped_column(Integer)
    cache_write_tokens: Mapped[int | None] = mapped_column(Integer)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    provider_request_id: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class FindingObservation(IdMixin, Base):
    """One finding of one run, in the order in which they are shown.

    Rejected ones are kept too: their reasons tell how to improve the prompt and the checks.
    An observation belongs to one run. Recognising the same problem in a later run is
    Phase 6.
    """

    __tablename__ = "finding_observations"
    __table_args__ = (
        UniqueConstraint("run_id", "position"),
        CheckConstraint(sql_in("category", Category), name="category_valid"),
        CheckConstraint(sql_in("severity", Severity), name="severity_valid"),
        CheckConstraint(sql_in("confidence", Confidence), name="confidence_valid"),
        CheckConstraint(
            f"rejected_because IS NULL OR {sql_in('rejected_because', RejectReason)}",
            name="rejected_because_valid",
        ),
    )

    run_id: Mapped[int] = mapped_column(ForeignKey("review_runs.id", ondelete="RESTRICT"))
    position: Mapped[int] = mapped_column(Integer)
    rejected_because: Mapped[str | None] = mapped_column(String(32))  # null: accepted
    path: Mapped[str] = mapped_column(Text)
    start_line: Mapped[int] = mapped_column(Integer)
    end_line: Mapped[int] = mapped_column(Integer)
    category: Mapped[str] = mapped_column(String(32))
    severity: Mapped[str] = mapped_column(String(16))
    confidence: Mapped[str] = mapped_column(String(16))
    title: Mapped[str] = mapped_column(Text)
    explanation: Mapped[str] = mapped_column(Text)
    recommendation: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
