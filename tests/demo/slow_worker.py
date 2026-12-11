"""Demo only: the normal worker, with one placeholder stage made slow.

Responsibility:
    Keep a run in progress long enough for a person to push to, or close, the pull
    request meanwhile. Real placeholder runs finish in about a second.

Owns:
    The artificial delay. Remove this file once real reviews take that long.

Does not own:
    Anything else: every other stage and limit is the real worker's.

Boundaries:
    Mounted by ``compose.demo.yaml``; never part of the image. See
    ``docs/runbooks/check-run-demo.md``.
"""

import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any, Final
from unittest.mock import patch

from review_agent.runs import worker
from review_agent.runs.pipeline import Stage, create_stages

DELAY_S: Final = 45
SLOW_STAGE: Final = "primary_review"


def _wait(_run_id: int) -> dict[str, Any]:
    time.sleep(DELAY_S)
    return {"placeholder": True, "demo_delay_s": DELAY_S}


def _slow_stages(
    open_check: Callable[[int], dict[str, Any]], publish: Callable[[int], dict[str, Any]]
) -> tuple[Stage, ...]:
    return tuple(
        replace(stage, execute=_wait) if stage.name == SLOW_STAGE else stage
        for stage in create_stages(open_check, publish)
    )


def setup_worker() -> None:
    """Start the real worker with the slow stage; needs a configured GitHub App."""
    with patch.object(worker, "create_stages", _slow_stages):
        worker.setup_worker()
