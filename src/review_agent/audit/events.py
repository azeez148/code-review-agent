"""Write audit events inside the caller's transaction.

Responsibility:
    One function, ``record_audit``, used by services whenever they make a change that
    must be accountable.

Owns:
    Filling the correlation ID from the request context and redacting ``details``.

Does not own:
    Transactions: the caller passes its session, so the audit row commits or rolls
    back together with the change it describes (ADR-0015).

Boundaries:
    ``details`` must hold identifiers and short facts, never code, payloads or
    secrets; redaction is a safety net, not permission.
"""

from typing import Any

import structlog
from sqlalchemy.orm import Session

from review_agent.audit.models import ACTOR_TYPES, OUTCOMES, AuditEvent
from review_agent.log import redact_structure


def record_audit(
    session: Session,
    *,
    action: str,
    resource_type: str,
    resource_id: str | int,
    actor_type: str = "system",
    actor: str | None = None,
    outcome: str = "success",
    github_installation_id: int | None = None,
    delivery_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> AuditEvent:
    """Add an audit event to ``session`` (it commits with the caller's transaction).

    The correlation ID is the current request ID from the logging context, if any,
    which links the audit row to the log lines of the same request.

    Raises:
        ValueError: for an unknown ``actor_type`` or ``outcome``; the database would
            reject them too, but failing here gives a clearer error.
    """
    if actor_type not in ACTOR_TYPES:
        msg = f"unknown audit actor_type: {actor_type}"
        raise ValueError(msg)
    if outcome not in OUTCOMES:
        msg = f"unknown audit outcome: {outcome}"
        raise ValueError(msg)

    redacted = redact_structure(details) if details is not None else None
    event = AuditEvent(
        action=action,
        resource_type=resource_type,
        resource_id=str(resource_id),
        actor_type=actor_type,
        actor=actor,
        outcome=outcome,
        github_installation_id=github_installation_id,
        correlation_id=structlog.contextvars.get_contextvars().get("request_id"),
        delivery_id=delivery_id,
        details=redacted if isinstance(redacted, dict) else None,
    )
    session.add(event)
    return event
