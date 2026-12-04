"""Unit tests for shared FastAPI dependencies."""

from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from review_agent.dependencies import SessionFactoryDep
from review_agent.main import create_app
from review_agent.settings import Environment, LogFormat, Settings


def test_handlers_receive_the_lifespan_session_factory() -> None:
    settings = Settings(
        _env_file=None,
        database_url="postgresql://u:p@127.0.0.1:1/none",
        app_env=Environment.TEST,
        log_format=LogFormat.JSON,
    )
    app = create_app(settings)
    seen: list[object] = []

    @app.get("/_test/factory")
    def capture(factory: SessionFactoryDep) -> dict[str, str]:
        seen.append(factory)
        return {"status": "ok"}

    with TestClient(app) as client:
        assert client.get("/_test/factory").status_code == 200
        assert seen == [app.state.session_factory]
        assert isinstance(seen[0], sessionmaker)
