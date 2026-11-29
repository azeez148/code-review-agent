"""Database access: engine, sessions, transactions and the declarative base.

Responsibility:
    Provide the shared plumbing every module uses to talk to PostgreSQL.

Owns:
    Engine and pool configuration (``engine``), the transaction helper, and the
    declarative ``Base`` with its constraint naming convention (``base``).

Does not own:
    Domain models or queries. Each domain module (``runs``, ``findings``, ...)
    defines its own models on ``Base`` and its own query functions.

Boundaries:
    Service functions own transactions via ``transaction()``. Routes and query
    helpers never commit (ADR-0004).
"""
