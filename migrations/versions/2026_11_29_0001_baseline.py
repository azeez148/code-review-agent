"""Baseline: the empty starting point of the migration history.

Revision ID: 0001
Revises:
Create Date: 2026-11-29

No tables yet. Domain tables arrive in the phase that needs them (installations,
repositories, pull requests and webhook deliveries in Phase 2).
"""

from collections.abc import Sequence

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """No schema changes; this revision only anchors the history."""


def downgrade() -> None:
    """No schema changes to undo."""
