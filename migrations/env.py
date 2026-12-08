"""Alembic migration environment: connects Alembic to our settings, logging and models.

Responsibility:
    Tell Alembic which database to migrate and which models describe the target
    schema, for both online (connected) and offline (SQL script) runs.

Owns:
    How migrations obtain their database URL and connection options.

Does not own:
    The schema itself (``review_agent.db.base`` and domain models) or the
    migration scripts in ``versions/``.

Boundaries:
    The URL comes from ``DATABASE_URL`` via ``Settings``, or from
    ``config.attributes["database_url"]`` when Alembic is invoked programmatically
    (tests). It is never written to ``alembic.ini``. Migrations run without a
    statement timeout, because index builds and backfills can legitimately be slow.
"""

from alembic import context
from sqlalchemy import create_engine, pool

import review_agent.db.models  # noqa: F401  - registers every table on Base.metadata
from review_agent.db.base import Base
from review_agent.log import configure_logging
from review_agent.settings import get_settings

config = context.config
target_metadata = Base.metadata


def _database_url() -> str:
    """Return the URL to migrate: a programmatic override, else the settings value."""
    override = config.attributes.get("database_url")
    if isinstance(override, str):
        return override
    settings = get_settings()
    configure_logging(settings)
    return settings.database_url.get_secret_value()


def run_migrations_offline() -> None:
    """Emit migration SQL to stdout without connecting (``alembic upgrade --sql``)."""
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Apply migrations over a dedicated, unpooled connection.

    ``NullPool`` closes the connection when done: a migration run is a one-off
    process, not a long-lived server. Each migration runs in its own transaction,
    so a failure leaves the database at the last successful revision (PostgreSQL
    supports transactional DDL).
    """
    engine = create_engine(
        _database_url(),
        poolclass=pool.NullPool,
        connect_args={"application_name": "review-agent-migrate", "connect_timeout": 5},
    )
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            transaction_per_migration=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
