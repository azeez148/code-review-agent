"""ORM model for recorded webhook deliveries.

Responsibility:
    Remember every authenticated delivery exactly once, with its processing outcome.

Owns:
    The ``webhook_deliveries`` table.

Does not own:
    Signature verification and processing (Tasks 3 and 4), or payload purging
    (a retention job, later phase).

Boundaries:
    ``UNIQUE(delivery_id)`` is what makes intake idempotent: GitHub's
    ``X-GitHub-Delivery`` ID is reused when a delivery is redelivered. The installation
    is stored as GitHub's ID, not a foreign key, because a delivery may arrive before
    (or after deletion of) the installation row it mentions.
"""

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, CheckConstraint, DateTime, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from review_agent.db.base import Base, IdMixin

DELIVERY_STATUSES = ("received", "processed", "ignored", "failed")

# Raw payloads are untrusted and can contain code text; keep them only this long.
PAYLOAD_RETENTION_DAYS = 14


class WebhookDelivery(IdMixin, Base):
    """One delivery from GitHub, recorded after its signature was verified."""

    __tablename__ = "webhook_deliveries"
    __table_args__ = (
        CheckConstraint(
            "status IN ('received', 'processed', 'ignored', 'failed')", name="status_valid"
        ),
    )

    delivery_id: Mapped[str] = mapped_column(String(64), unique=True)
    event: Mapped[str] = mapped_column(String(64))
    action: Mapped[str | None] = mapped_column(String(64))
    github_installation_id: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(16), server_default="received")
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_type: Mapped[str | None] = mapped_column(String(128))
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
