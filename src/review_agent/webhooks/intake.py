"""Record an authenticated webhook delivery exactly once.

Responsibility:
    Decide whether a verified delivery is new, a duplicate, or to be ignored, and
    store it in ``webhook_deliveries`` in one transaction.

Owns:
    The deduplication statement, the list of handled events, and the ignore rules
    (our own bot, events we don't handle yet).

Does not own:
    HTTP concerns (``webhooks.router``) or processing the event into installations,
    repositories and pull requests (``webhooks.handlers``, Phase 2 Task 4).

Boundaries:
    Callers must have verified the signature first: nothing unauthenticated reaches
    this module. Runs synchronously (sync SQLAlchemy, ADR-0004); async callers use a
    threadpool.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from sqlalchemy import func, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from review_agent.db.engine import transaction
from review_agent.webhooks.models import WebhookDelivery

# Events turned into domain state by Task 4's handlers. check_run and issue_comment
# are subscribed for later phases (3 and 6) and are recorded as ignored until then.
HANDLED_EVENTS: Final = frozenset({"installation", "installation_repositories", "pull_request"})


class IntakeOutcome(StrEnum):
    """What happened to a delivery; the router maps each outcome to a response."""

    ACCEPTED = "accepted"
    IGNORED = "ignored"
    DUPLICATE = "duplicate"


@dataclass(frozen=True, slots=True)
class Delivery:
    """A verified delivery: identifiers from the headers plus the parsed JSON body."""

    delivery_id: str
    event: str
    payload: dict[str, Any]

    @property
    def action(self) -> str | None:
        """The payload's ``action`` (e.g. ``opened``), if it is a short string."""
        action = self.payload.get("action")
        return action if isinstance(action, str) and len(action) <= 64 else None

    @property
    def github_installation_id(self) -> int | None:
        """The installation the delivery is about, if the payload names one."""
        installation = self.payload.get("installation")
        if isinstance(installation, dict):
            installation_id = installation.get("id")
            if isinstance(installation_id, int) and not isinstance(installation_id, bool):
                return installation_id
        return None

    @property
    def sender_login(self) -> str | None:
        """Login of the account whose action caused the delivery."""
        sender = self.payload.get("sender")
        login = sender.get("login") if isinstance(sender, dict) else None
        return login if isinstance(login, str) else None


def ignore_reason(delivery: Delivery, bot_login: str | None) -> str | None:
    """Return why a delivery should be recorded but not processed, or ``None``.

    Our own bot's activity is ignored so the App can never trigger itself in a loop.
    """
    if bot_login is not None and delivery.sender_login == bot_login:
        return "own_bot"
    if delivery.event not in HANDLED_EVENTS:
        return "unhandled_event"
    return None


def record_delivery(
    session_factory: sessionmaker[Session], delivery: Delivery, *, bot_login: str | None
) -> IntakeOutcome:
    """Store ``delivery`` once and report whether it was new, ignored or a duplicate.

    Deduplication is a single ``INSERT ... ON CONFLICT (delivery_id) DO NOTHING
    RETURNING id``: the database decides, so two identical deliveries arriving at the
    same moment still produce exactly one row (a check-then-insert would race).
    """
    status = "ignored" if ignore_reason(delivery, bot_login) else "received"
    statement = (
        insert(WebhookDelivery)
        .values(
            delivery_id=delivery.delivery_id,
            event=delivery.event,
            action=delivery.action,
            github_installation_id=delivery.github_installation_id,
            status=status,
            payload=delivery.payload,
        )
        .on_conflict_do_nothing(index_elements=[WebhookDelivery.delivery_id])
        .returning(WebhookDelivery.id)
    )
    with transaction(session_factory) as session:
        new_id = session.execute(statement).scalar_one_or_none()

    if new_id is None:
        return IntakeOutcome.DUPLICATE
    return IntakeOutcome.IGNORED if status == "ignored" else IntakeOutcome.ACCEPTED


def set_delivery_status(
    session: Session, delivery_id: str, status: str, error_type: str | None = None
) -> None:
    """Record a delivery's processing result (``processed``, ``ignored`` or ``failed``).

    Runs in the caller's transaction, so a successful handler's state changes and the
    ``processed`` status commit together, or not at all.
    """
    session.execute(
        update(WebhookDelivery)
        .where(WebhookDelivery.delivery_id == delivery_id)
        .values(status=status, error_type=error_type, processed_at=func.now())
    )
