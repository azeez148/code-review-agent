"""Audit trail: an append-only record of who did what, when, and with what result.

Responsibility:
    Record significant actions (runs created, skipped, superseded, ...) in the
    database, in the same transaction as the change they describe.

Owns:
    ``models``: the ``audit_events`` table. ``events``: ``record_audit``.

Does not own:
    Operational logging (``log``), which is for debugging, not accountability.

Boundaries:
    Append-only: a database trigger (migration 0003) rejects UPDATE and DELETE.
    Never stores secrets or code (ADR-0015); ``details`` is redacted like log lines.
"""
