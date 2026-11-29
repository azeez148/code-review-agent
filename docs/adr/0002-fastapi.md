# ADR-0002: FastAPI for the HTTP layer

- **Status:** Proposed
- **Date:** 2026-11-26

## Context
We need a webhook endpoint that responds within 10 seconds (verified, see the artifact's platform facts), a JSON API for the Angular dashboard, and Pydantic models shared with config and LLM schemas.

## Decision
FastAPI, with an app factory. `Depends` is used at the HTTP edge only. Services take their collaborators through constructor arguments. No DI container.

## Alternatives considered
- **Django (+DRF or Ninja):** gives auth and admin for free, but the ORM and async story fit worse, and it hides more of what we want to learn.
- **Litestar:** capable, but a smaller ecosystem.

## Consequences
- **Advantages:** Pydantic-native, explicit, generates OpenAPI (which feeds the Angular client).
- **Disadvantages:** auth, sessions and CSRF have to be assembled by hand (Phase 9).
- **Risks:** low.
