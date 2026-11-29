"""Integration test: readiness reports ready against a real PostgreSQL."""

import pytest
from fastapi.testclient import TestClient

from review_agent.main import create_app
from review_agent.settings import Settings

pytestmark = pytest.mark.integration


def test_readyz_is_200_when_the_database_is_reachable(db_settings: Settings) -> None:
    with TestClient(create_app(db_settings)) as client:
        response = client.get("/readyz")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "checks": {"database": "ok"}}
