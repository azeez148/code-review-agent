"""Unit tests for review_agent.db.base: deterministic constraint names."""

from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    Integer,
    MetaData,
    Table,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql.base import PGDialect
from sqlalchemy.schema import CreateTable

from review_agent.db.base import NAMING_CONVENTION, Base


def test_base_metadata_uses_the_project_naming_convention() -> None:
    assert dict(Base.metadata.naming_convention) == NAMING_CONVENTION


def test_constraints_get_deterministic_names() -> None:
    # A separate MetaData, so these example tables never leak into Base.metadata
    # (which Alembic compares against the database).
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    Table("repositories", metadata, Column("id", Integer, primary_key=True))
    pull_requests = Table(
        "pull_requests",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("repository_id", ForeignKey("repositories.id"), nullable=False),
        Column("number", Integer, nullable=False),
        UniqueConstraint("repository_id", "number"),
        CheckConstraint("number > 0", name="number_positive"),
    )

    dialect = PGDialect()  # type: ignore[no-untyped-call]  # SQLAlchemy dialects are untyped
    ddl = str(CreateTable(pull_requests).compile(dialect=dialect))

    assert "CONSTRAINT pk_pull_requests" in ddl
    assert "CONSTRAINT fk_pull_requests_repository_id_repositories" in ddl
    assert "CONSTRAINT uq_pull_requests_repository_id_number" in ddl
    assert "CONSTRAINT ck_pull_requests_number_positive" in ddl
