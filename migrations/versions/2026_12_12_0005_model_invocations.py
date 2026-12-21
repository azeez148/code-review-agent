"""Paid model calls: what they cost, and the basis for the spending limits.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-12

Phase 5a, Task 2. ``cost_usd`` holds the reserved amount until the real cost is known, so
the sum over a run or a month always includes calls in progress.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply this revision."""
    op.create_table(
        "model_invocations",
        sa.Column("run_id", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="reserved", nullable=False),
        sa.Column("reason", sa.String(length=64), nullable=True),
        sa.Column("model", sa.String(length=64), nullable=False),
        sa.Column("answered_by", sa.String(length=64), nullable=True),
        sa.Column("prompt_version", sa.String(length=32), nullable=False),
        sa.Column("reserved_usd", sa.Numeric(precision=12, scale=8), nullable=False),
        sa.Column("cost_usd", sa.Numeric(precision=12, scale=8), nullable=False),
        sa.Column("estimated_input_tokens", sa.Integer(), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("cache_read_tokens", sa.Integer(), nullable=True),
        sa.Column("cache_write_tokens", sa.Integer(), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("provider_request_id", sa.String(length=128), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.CheckConstraint(
            "status IN ('completed', 'failed', 'invalid', 'refused', 'reserved', 'truncated')",
            name=op.f("ck_model_invocations_status_valid"),
        ),
        sa.CheckConstraint(
            "(status = 'reserved') = (finished_at IS NULL)",
            name=op.f("ck_model_invocations_finished_when_settled"),
        ),
        sa.CheckConstraint(
            "reserved_usd >= 0 AND cost_usd >= 0",
            name=op.f("ck_model_invocations_amounts_non_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["review_runs.id"],
            name=op.f("fk_model_invocations_run_id_review_runs"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_model_invocations")),
    )
    op.create_index(op.f("ix_model_invocations_run_id"), "model_invocations", ["run_id"])
    op.create_index(op.f("ix_model_invocations_created_at"), "model_invocations", ["created_at"])


def downgrade() -> None:
    """Revert this revision."""
    op.drop_table("model_invocations")
