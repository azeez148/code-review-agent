"""Recovery sweep: put abandoned review runs back in the queue.

Responsibility:
    Find active runs nobody is working on and write a new outbox message for each.

Owns:
    What counts as abandoned, and how often a run may be re-queued.

Does not own:
    Claiming or executing runs (``runs.pipeline``) or publishing (``runs.relay``,
    whose process calls this periodically).

Boundaries:
    Never changes a run's status: a wrong guess only produces a duplicate message,
    which workers ignore. The attempt limit in ``runs.pipeline`` stops endless loops.
"""

from datetime import timedelta
from typing import Final

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from review_agent.audit.events import record_audit
from review_agent.db.engine import transaction
from review_agent.log import get_logger
from review_agent.runs.models import OutboxMessage, ReviewRun
from review_agent.runs.service import REVIEW_RUN_TOPIC, installation_id_of
from review_agent.runs.states import ACTIVE_RUN_STATUSES

SWEEP_INTERVAL_S: Final = 30.0
BATCH_SIZE: Final = 100
# An expired lease means the worker is gone. Give a re-queued run time to be claimed
# before queueing it again.
REQUEUE_PAUSE: Final = timedelta(minutes=1)
# A run without a lease may be waiting for a normal retry (at most 5 minutes).
STALE_AFTER: Final = timedelta(minutes=10)

_log = get_logger(__name__)


def sweep_once(session_factory: sessionmaker[Session]) -> int:
    """Re-queue abandoned runs; return how many."""
    # Still waiting in our own outbox (for example during a broker outage): no need
    # to add another message.
    unsent = select(OutboxMessage.id).where(
        OutboxMessage.published_at.is_(None),
        OutboxMessage.topic == REVIEW_RUN_TOPIC,
        OutboxMessage.payload["run_id"].as_integer() == ReviewRun.id,
    )
    with transaction(session_factory) as session:
        runs = session.scalars(
            select(ReviewRun)
            .where(
                ReviewRun.status.in_(ACTIVE_RUN_STATUSES),
                or_(
                    and_(
                        ReviewRun.lease_expires_at < func.now(),
                        ReviewRun.updated_at < func.now() - REQUEUE_PAUSE,
                    ),
                    and_(
                        ReviewRun.lease_expires_at.is_(None),
                        ReviewRun.updated_at < func.now() - STALE_AFTER,
                    ),
                ),
                ~unsent.exists(),
            )
            .order_by(ReviewRun.id)
            .limit(BATCH_SIZE)
            .with_for_update(skip_locked=True)
        ).all()
        for run in runs:
            reason = "stale" if run.lease_expires_at is None else "lease_expired"
            run.updated_at = func.now()
            session.add(OutboxMessage(topic=REVIEW_RUN_TOPIC, payload={"run_id": run.id}))
            record_audit(
                session,
                action="review_run_requeued",
                resource_type="review_run",
                resource_id=run.id,
                github_installation_id=installation_id_of(session, run.id),
                details={"reason": reason},
            )
            _log.warning("review_run_requeued", run_id=run.id, reason=reason)
        return len(runs)
