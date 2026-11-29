# ADR-0015: Append-only audit events

- **Status:** Proposed
- **Date:** 2026-11-26

## Context
Model calls, publications, configuration changes and approvals need a trustworthy, queryable history, separate from debug logs.

## Decision
- An `audit_events` table: actor, actor type, tenant, resource, action, outcome, correlation ID, delivery ID, metadata.
- Written in the same transaction as the change it records.
- The application DB role gets INSERT and SELECT only.
- Kept separate from structlog operational logs.
- Never stores secrets, tokens or code bodies.
- Hash-chaining for tamper evidence comes in Phase 10 or later.

## Alternatives considered
Logs only (not queryable or trustworthy); an external audit service (premature).

## Consequences
- **Advantages:** queryable and consistent with domain state.
- **Disadvantages:** table growth. Needs a retention policy.
