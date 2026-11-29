# ADR-0003: PostgreSQL as system of record

- **Status:** Proposed
- **Date:** 2026-11-26

## Context
We need transactional integrity across webhook intake, run creation and the outbox, plus uniqueness constraints for idempotency.

## Decision
PostgreSQL 17+ holds domain data, workflow state (runs, stages, leases), the transactional outbox (ADR-0005) and audit events. We rely on partial unique indexes, `FOR UPDATE SKIP LOCKED` (for the outbox relay), JSONB, and possibly RLS later. Job delivery goes through the message broker (ADR-0005). Postgres stays the source of truth for whether a run should execute.

## Alternatives considered
- **MySQL:** weaker partial index support.
- **SQLite:** no concurrent writers and no SKIP LOCKED.

## Consequences
- **Advantages:** one source of truth for state. The outbox makes "save the run and enqueue its job" atomic.
- **Disadvantages:** the outbox table needs pruning of published rows.
- **Risks:** low.
