"""Shared fixtures for all tests."""

import logging
from collections.abc import Iterator

import pytest
import structlog

from review_agent.log import clear_request_context


@pytest.fixture(autouse=True)
def _reset_logging() -> Iterator[None]:
    """Give each test a clean logging configuration and an empty request context.

    ``configure_logging`` mutates process-global state (root handlers, structlog
    config), so without this one test's configuration would leak into the next.
    """
    clear_request_context()
    yield
    clear_request_context()
    structlog.reset_defaults()
    logging.getLogger().handlers.clear()
