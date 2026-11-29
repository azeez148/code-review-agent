# ADR-0019: Tenancy and rollout model

- **Status:** Approved (owner, 2026-11-26)
- **Date:** 2026-11-26

## Context
The product is intended for external users eventually. Tenancy shapes the data model, credential handling, privacy and cost.

## Decision
The data model is multi-tenant-ready from day 1: `installation_id` on all tenant data. It is operated first for the owner's own repositories, then as a private-beta SaaS using platform LLM keys. Self-hosting and BYOK are evaluated before the public release.

## Open questions
Who pays for tokens; stance on provider data retention; privacy policy; data deletion on uninstall.

## Consequences
Tenant scoping is enforced in queries and tests from Phase 2, even while there is one real tenant.
