"""What the model found in each run, and honest outcomes for runs.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-12

Phase 5a, Task 4. Until now every completed run was stored as ``passed`` and partial,
although nothing had been reviewed. Those rows become ``not_reviewed``.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OUTCOME_RULE = "ck_review_runs_outcome_matches_status"


def _set_outcomes(allowed: str) -> None:
    op.create_check_constraint(
        op.f(_OUTCOME_RULE),
        "review_runs",
        "(status = 'completed') = (outcome IS NOT NULL) "
        f"AND (outcome IS NULL OR outcome IN ({allowed}))",
    )


def upgrade() -> None:
    """Apply this revision."""
    op.create_table(
        "finding_observations",
        sa.Column("run_id", sa.BigInteger(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("rejected_because", sa.String(length=32), nullable=True),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("confidence", sa.String(length=16), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("explanation", sa.Text(), nullable=False),
        sa.Column("recommendation", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.CheckConstraint(
            "category IN ('bug', 'concurrency', 'error_handling', 'performance', 'security')",
            name=op.f("ck_finding_observations_category_valid"),
        ),
        sa.CheckConstraint(
            "severity IN ('critical', 'high', 'low', 'medium')",
            name=op.f("ck_finding_observations_severity_valid"),
        ),
        sa.CheckConstraint(
            "confidence IN ('high', 'low', 'medium')",
            name=op.f("ck_finding_observations_confidence_valid"),
        ),
        sa.CheckConstraint(
            "rejected_because IS NULL OR rejected_because IN ('duplicate', 'low_confidence', "
            "'no_text', 'outside_change', 'over_limit', 'quote_elsewhere', 'quote_not_found', "
            "'quote_too_short', 'unknown_file')",
            name=op.f("ck_finding_observations_rejected_because_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["review_runs.id"],
            name=op.f("fk_finding_observations_run_id_review_runs"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_finding_observations")),
        sa.UniqueConstraint(
            "run_id", "position", name=op.f("uq_finding_observations_run_id_position")
        ),
    )

    op.drop_constraint(op.f(_OUTCOME_RULE), "review_runs", type_="check")
    op.execute("UPDATE review_runs SET outcome = 'not_reviewed' WHERE outcome = 'passed'")
    _set_outcomes("'blocked', 'changes_requested', 'not_reviewed', 'passed', 'reviewed'")


def downgrade() -> None:
    """Revert this revision. Back to the old wording: every completed run "passed"."""
    op.drop_constraint(op.f(_OUTCOME_RULE), "review_runs", type_="check")
    op.execute(
        "UPDATE review_runs SET outcome = 'passed', partial = true "
        "WHERE outcome IN ('not_reviewed', 'reviewed')"
    )
    _set_outcomes("'blocked', 'changes_requested', 'passed'")
    op.drop_table("finding_observations")
