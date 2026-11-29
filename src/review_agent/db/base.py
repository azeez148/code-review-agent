"""Declarative base shared by all ORM models, with deterministic constraint names.

Responsibility:
    Define the single ``Base`` class and ``MetaData`` that every model and every
    Alembic migration refer to.

Owns:
    ``Base`` and ``NAMING_CONVENTION``.

Does not own:
    Any table definition. Models live in the domain module that owns them.

Boundaries:
    Alembic's ``env.py`` imports ``Base.metadata`` to compare models with the
    database, so every model module must be imported before autogenerate runs.
"""

from typing import Final

from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

# Deterministic constraint names. Without them PostgreSQL invents names, and a later
# migration that alters or drops a constraint has to guess what it is called.
NAMING_CONVENTION: Final[dict[str, str]] = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Base class for all ORM models; carries the shared ``MetaData``."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)
