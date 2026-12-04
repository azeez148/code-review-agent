"""FastAPI dependencies shared by routers.

Responsibility:
    Hand request handlers the process-wide resources created in the app lifespan.

Owns:
    ``SessionFactoryDep`` and ``SettingsDep`` and the functions behind them.

Does not own:
    Creating those resources (``main`` lifespan, ``db.engine``) or transactions.

Boundaries:
    Handlers receive the session *factory*, not an open session: the service code
    they call opens its own unit of work with ``db.engine.transaction(factory)``, so
    transaction boundaries stay visible in the code that owns them (ADR-0004), instead
    of being hidden in a per-request wrapper. Kept outside ``db`` so the database
    package does not depend on FastAPI.
"""

from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import Session, sessionmaker

from review_agent.settings import Settings


def get_session_factory(request: Request) -> sessionmaker[Session]:
    """Return the session factory the lifespan stored on ``app.state``."""
    factory: sessionmaker[Session] = request.app.state.session_factory
    return factory


def get_settings_from_app(request: Request) -> Settings:
    """Return the settings this app was built with (``create_app`` stores them).

    Using the app's own settings, rather than the global ``get_settings()``, lets
    tests build apps with different configurations in one process.
    """
    settings: Settings = request.app.state.settings
    return settings


SessionFactoryDep = Annotated[sessionmaker[Session], Depends(get_session_factory)]
SettingsDep = Annotated[Settings, Depends(get_settings_from_app)]
