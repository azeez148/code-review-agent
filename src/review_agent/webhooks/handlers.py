"""Process recorded deliveries into installation, repository and pull request state.

Responsibility:
    For each handled event, validate the payload and apply its snapshot through
    ``github.store``, then record the delivery's result.

Owns:
    The event-to-handler mapping, the processing transaction, and the failure
    classification (``error_type``) written to ``webhook_deliveries``.

Does not own:
    Recording deliveries (``webhooks.intake``), the SQL of each write
    (``github.store``), or payload shapes (``github.payloads``).

Boundaries:
    Persist first, process second: the delivery is already committed before this runs.
    A handler's changes and the ``processed`` status commit in one transaction; if
    anything fails, that transaction rolls back and a separate one records ``failed``,
    so the delivery stays replayable (the Phase 6 sweep). Handlers apply the full
    snapshot each event carries rather than interpreting individual actions.
"""

from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Final

from pydantic import ValidationError
from sqlalchemy.orm import Session, sessionmaker

from review_agent.db.engine import transaction
from review_agent.github import store
from review_agent.github.payloads import (
    InstallationEvent,
    InstallationRepositoriesEvent,
    PullRequestEvent,
)
from review_agent.log import get_logger
from review_agent.runs.service import cancel_inaccessible_runs, sync_runs
from review_agent.webhooks.intake import Delivery, set_delivery_status

_log = get_logger(__name__)

PROCESSED: Final = "processed"
IGNORED: Final = "ignored"
FAILED: Final = "failed"


class UnknownInstallationError(Exception):
    """The event names an installation we have never recorded."""


@dataclass(frozen=True, slots=True)
class ProcessingResult:
    """The final status of a delivery and, for failures, a short error classification."""

    status: str
    error_type: str | None = None


# Arguments: session, delivery, and the allowlist of repositories to review.
Handler = Callable[[Session, Delivery, Collection[str]], str]


def handle_installation(session: Session, delivery: Delivery, _allowed: Collection[str]) -> str:
    """Mirror an installation and its listed repositories; soft-delete on ``deleted``.

    Uninstalling or suspending the App cancels its active runs.
    """
    event = InstallationEvent.model_validate(delivery.payload)
    installation_id = store.upsert_installation(session, event.installation)
    if event.action == "deleted":
        store.mark_installation_deleted(session, event.installation.id)
    elif event.repositories:
        store.upsert_repositories(session, installation_id, event.repositories)
    cancel_inaccessible_runs(session, event.installation.id, delivery_id=delivery.delivery_id)
    return PROCESSED


def handle_installation_repositories(
    session: Session, delivery: Delivery, _allowed: Collection[str]
) -> str:
    """Add repositories the App gained; soft-delete those it lost and cancel their runs."""
    event = InstallationRepositoriesEvent.model_validate(delivery.payload)
    installation_id = store.upsert_installation(session, event.installation)
    store.upsert_repositories(session, installation_id, event.repositories_added)
    store.mark_repositories_removed(session, (repo.id for repo in event.repositories_removed))
    cancel_inaccessible_runs(session, event.installation.id, delivery_id=delivery.delivery_id)
    return PROCESSED


def handle_pull_request(
    session: Session, delivery: Delivery, review_repositories: Collection[str]
) -> str:
    """Apply the PR snapshot unless a newer one is stored, then bring its runs in line.

    The payload names the installation by ID only, so an installation we have never
    seen cannot be created here; that delivery fails as ``unknown_installation`` and
    is replayed once the installation is known.
    """
    event = PullRequestEvent.model_validate(delivery.payload)
    installation = store.find_installation(session, event.installation.id)
    if installation is None:
        raise UnknownInstallationError
    if installation.deleted_at is not None:
        return IGNORED

    repo_ids = store.upsert_repositories(session, installation.id, [event.repository])
    pr_id = store.upsert_pull_request(session, repo_ids[event.repository.id], event.pull_request)
    if pr_id is None:
        _log.info(
            "stale_pull_request_event_skipped",
            pr_number=event.pull_request.number,
            github_repo_id=event.repository.id,
        )
        return PROCESSED

    # Same transaction: the PR update, its runs, the outbox message and the audit trail
    # commit together, or the whole delivery fails and stays replayable.
    sync_runs(
        session,
        pr_id,
        github_installation_id=event.installation.id,
        review_repositories=review_repositories,
        delivery_id=delivery.delivery_id,
    )
    return PROCESSED


HANDLERS: Final[dict[str, Handler]] = {
    "installation": handle_installation,
    "installation_repositories": handle_installation_repositories,
    "pull_request": handle_pull_request,
}


def _classify(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "payload_invalid"
    if isinstance(exc, UnknownInstallationError):
        return "unknown_installation"
    return type(exc).__name__


def process_delivery(
    session_factory: sessionmaker[Session],
    delivery: Delivery,
    *,
    review_repositories: Collection[str],
) -> ProcessingResult:
    """Run the delivery's handler and record its result; never raises for handler errors.

    Any exception rolls back the handler's transaction and is recorded as ``failed``
    with a classification. Validation errors are logged by field path only, without
    input values, because payloads can contain code and user content.
    """
    handler = HANDLERS.get(delivery.event)
    if handler is None:  # intake only passes handled events; defensive
        return ProcessingResult(IGNORED)

    try:
        with transaction(session_factory) as session:
            status = handler(session, delivery, review_repositories)
            set_delivery_status(session, delivery.delivery_id, status)
    except Exception as exc:  # deliberately broad: every failure must be recorded, not lost
        error_type = _classify(exc)
        fields = (
            [".".join(str(part) for part in err["loc"]) for err in exc.errors()]
            if isinstance(exc, ValidationError)
            else None
        )
        _log.warning(
            "webhook_processing_failed",
            delivery_id=delivery.delivery_id,
            github_event=delivery.event,
            error_type=error_type,
            invalid_fields=fields,
        )
        with transaction(session_factory) as session:
            set_delivery_status(session, delivery.delivery_id, FAILED, error_type)
        return ProcessingResult(FAILED, error_type)

    return ProcessingResult(status)
