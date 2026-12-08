"""ORM model for the append-only audit trail.

Responsibility:
    Define the ``audit_events`` table.

Owns:
    Columns, constraints and indexes of ``audit_events``.

Does not own:
    Writing events (``audit.events.record_audit``) or the append-only trigger, which
    is DDL in migration 0003.

Boundaries:
    The tenant is stored as GitHub's installation ID, not a foreign key, so the trail
    outlives purged rows. The attribute is ``details`` (column ``details``) because
    ``metadata`` is reserved by SQLAlchemy's declarative base.
"""

from datetime import datetime
from typing import Any, Final

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from review_agent.db.base import Base, IdMixin

ACTOR_TYPES: Final = ("system", "github", "user")
OUTCOMES: Final = ("success", "failure", "skipped")


class AuditEvent(IdMixin, Base):
    """One recorded action. Rows are never updated or deleted."""

    __tablename__ = "audit_events"
    __table_args__ = (
        CheckConstraint("actor_type IN ('github', 'system', 'user')", name="actor_type_valid"),
        CheckConstraint("outcome IN ('failure', 'skipped', 'success')", name="outcome_valid"),
        Index("ix_audit_events_installation_time", "github_installation_id", "occurred_at"),
        Index("ix_audit_events_resource", "resource_type", "resource_id"),
    )

    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    actor_type: Mapped[str] = mapped_column(String(16))
    actor: Mapped[str | None] = mapped_column(String(255))
    action: Mapped[str] = mapped_column(String(64))
    outcome: Mapped[str] = mapped_column(String(16))
    github_installation_id: Mapped[int | None] = mapped_column(BigInteger)
    resource_type: Mapped[str] = mapped_column(String(32))
    resource_id: Mapped[str] = mapped_column(String(64))
    correlation_id: Mapped[str | None] = mapped_column(String(128))
    delivery_id: Mapped[str | None] = mapped_column(String(64))
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
