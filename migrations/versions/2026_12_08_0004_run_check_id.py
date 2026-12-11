"""Remember which GitHub check run shows a review run.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-08

Phase 3b, Task 3. Nullable: a run has no check until a worker opens one.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply this revision."""
    op.add_column("review_runs", sa.Column("github_check_run_id", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    """Revert this revision."""
    op.drop_column("review_runs", "github_check_run_id")
