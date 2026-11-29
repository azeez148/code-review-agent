# ADR-0004: Sync SQLAlchemy 2.x with service-owned transactions

- **Status:** Approved (owner, 2026-11-26)
- **Date:** 2026-11-26

## Context
The workload's runtime is dominated by LLM and GitHub API latency (seconds per call), not by request concurrency. Async SQLAlchemy introduces lazy-loading pitfalls (`MissingGreenlet`) and doubles the concepts a learner has to hold.

## Decision
- SQLAlchemy 2.x with typed `Mapped[]` models and **sync** sessions. FastAPI runs sync endpoints in its threadpool.
- Workers scale by adding processes.
- Transactions are owned by service functions (`with session.begin():`). Routes and query helpers never commit.

## Alternatives considered
- **Async SQLAlchemy + async FastAPI:** higher concurrency per process, which we don't need yet.
- **SQLModel:** hides too much.
- **Raw psycopg:** more boilerplate, no migrations integration.

## Consequences
- **Advantages:** simpler mental model and debugging.
- **Disadvantages:** threads, not coroutines. Parallel LLM calls within a run need a thread pool.
- **Risks:** a later migration to async touches every module. It can be done module by module.
