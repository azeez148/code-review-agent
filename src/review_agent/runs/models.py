"""ORM models for review runs, their stages, and the transactional outbox.

Responsibility:
    Persist each review run's lifecycle and per-stage checkpoints, and the messages
    waiting to be published to the broker.

Owns:
    The ``review_runs``, ``review_stages`` and ``outbox_messages`` tables and their
    constraints.

Does not own:
    Transition rules (``runs.states``; constraints here are the backstop), run
    creation (Task 2), publishing (Task 3) or execution (Task 4).

Boundaries:
    "At most one active run per PR" is a partial unique index, so concurrent requests
    cannot both start a run. Check constraints are generated from the same enums as
    ``runs.states``, so code and schema cannot drift apart.
"""

from collections.abc import Iterable
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from review_agent.db.base import Base, IdMixin, TimestampMixin
from review_agent.github.models import SHA_LENGTH
from review_agent.runs.states import (
    ACTIVE_RUN_STATUSES,
    TERMINAL_RUN_STATUSES,
    RunOutcome,
    RunStatus,
    StageStatus,
)


def _sql_in(column: str, values: Iterable[str]) -> str:
    """Render ``column IN ('a', 'b')`` from enum members (sorted for stable DDL).

    Values come only from our own enums and constants, never from input, so building
    the SQL text here is safe.
    """
    rendered = ", ".join(f"'{value}'" for value in sorted(values))
    return f"{column} IN ({rendered})"


RUN_TRIGGERS = ("pull_request", "manual")


class ReviewRun(IdMixin, TimestampMixin, Base):
    """One review of one pull request at one head commit.

    Lease columns (``lease_owner``, ``lease_expires_at``) record which worker owns the
    run and until when; every worker write is fenced on them (Task 4).
    """

    __tablename__ = "review_runs"
    __table_args__ = (
        CheckConstraint(_sql_in("status", RunStatus), name="status_valid"),
        CheckConstraint(_sql_in("trigger", RUN_TRIGGERS), name="trigger_valid"),
        CheckConstraint(
            f"(status = 'completed') = (outcome IS NOT NULL) "
            f"AND (outcome IS NULL OR {_sql_in('outcome', RunOutcome)})",
            name="outcome_matches_status",
        ),
        CheckConstraint("(lease_owner IS NULL) = (lease_expires_at IS NULL)", name="lease_pair"),
        CheckConstraint(
            f"NOT ({_sql_in('status', TERMINAL_RUN_STATUSES)}) OR finished_at IS NOT NULL",
            name="finished_when_terminal",
        ),
        CheckConstraint("attempt >= 0", name="attempt_non_negative"),
        Index(
            "uq_review_runs_one_active_per_pr",
            "pull_request_id",
            unique=True,
            postgresql_where=text(_sql_in("status", ACTIVE_RUN_STATUSES)),
        ),
    )

    pull_request_id: Mapped[int] = mapped_column(
        ForeignKey("pull_requests.id", ondelete="RESTRICT"), index=True
    )
    head_sha: Mapped[str] = mapped_column(String(SHA_LENGTH))
    base_sha: Mapped[str] = mapped_column(String(SHA_LENGTH))
    trigger: Mapped[str] = mapped_column(String(32))
    # "<pr id>:<head sha>:<n>" for automatic runs; n counts attempts at that commit.
    idempotency_key: Mapped[str] = mapped_column(String(160), unique=True)
    status: Mapped[str] = mapped_column(String(16), server_default=RunStatus.QUEUED.value)
    outcome: Mapped[str | None] = mapped_column(String(32))
    partial: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    superseded_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("review_runs.id", ondelete="RESTRICT")
    )
    lease_owner: Mapped[str | None] = mapped_column(String(128))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    current_stage: Mapped[str | None] = mapped_column(String(64))
    github_check_run_id: Mapped[int | None] = mapped_column(BigInteger)  # set once opened
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ReviewStage(IdMixin, TimestampMixin, Base):
    """One stage of a run: the per-stage checkpoint that makes resuming possible."""

    __tablename__ = "review_stages"
    __table_args__ = (
        UniqueConstraint("run_id", "name"),
        CheckConstraint(_sql_in("status", StageStatus), name="status_valid"),
        CheckConstraint("attempt >= 0", name="attempt_non_negative"),
    )

    run_id: Mapped[int] = mapped_column(ForeignKey("review_runs.id", ondelete="RESTRICT"))
    name: Mapped[str] = mapped_column(String(64))
    position: Mapped[int] = mapped_column(Integer)  # execution order within the run
    status: Mapped[str] = mapped_column(String(16), server_default=StageStatus.PENDING.value)
    attempt: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_type: Mapped[str | None] = mapped_column(String(128))
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class OutboxMessage(IdMixin, Base):
    """A message to publish to the broker, written in the same transaction as its cause.

    Payloads carry identifiers only (for example ``{"run_id": 42}``), never code or
    secrets: consumers load the current state from the database.
    """

    __tablename__ = "outbox_messages"
    __table_args__ = (
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        # The relay's "what is left to send?" query stays fast however many rows
        # have been published.
        Index(
            "ix_outbox_messages_unpublished",
            "available_at",
            postgresql_where=text("published_at IS NULL"),
        ),
    )

    topic: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    last_error: Mapped[str | None] = mapped_column(String(128))
