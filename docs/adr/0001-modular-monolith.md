# ADR-0001: Modular monolith

- **Status:** Proposed
- **Date:** 2026-11-26

## Context
One developer, a learning project, and modest initial load. The domains (webhooks, runs, review, findings, GitHub publishing) are tightly coupled through the review run lifecycle.

## Decision
Build one codebase and one container image, run as two process types: `api` (FastAPI) and `worker`. Modules under `src/review_agent/` have explicit ownership. An import-linter contract in CI enforces the key boundaries:
- only `github/` calls GitHub;
- only `llm/` calls model providers;
- `review/` and `llm/` never import `github/`.

## Alternatives considered
- **Microservices:** network boundaries, distributed transactions and deployment overhead, with no scaling need to justify them.
- **Serverless functions:** a poor fit for multi-minute review jobs.

## Consequences
- **Advantages:** simple deploys, local refactoring, single-DB transactions.
- **Disadvantages:** boundaries depend on discipline.
- **Risks:** boundary erosion. Mitigated by import-linter in CI.
- **Follow-ups:** the analyzer sandbox (ADR-0013) is the first separately isolated component, for security reasons rather than scale.
