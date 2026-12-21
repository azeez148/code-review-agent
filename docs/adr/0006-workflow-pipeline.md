# ADR-0006: Persisted stage pipeline as the workflow engine

- **Status:** Proposed
- **Date:** 2026-11-26

## Context
A review is a fixed, mostly linear list of stages, some of them optional. It needs crash recovery, cancellation and supersession. It does not need dynamic branching.

## Decision
A run state machine (`queued`, `running`, `completed`, `failed`, `cancelled`, `superseded`) with an outcome and a `partial` flag. The outcome says whether the code was `reviewed` or `not_reviewed` (Phase 5a); the verdicts `passed`, `changes_requested` and `blocked` are reserved for the policy stage (Phase 11).
- Each stage is idempotent and checkpointed in `review_stages`.
- On resume, stages that already succeeded are skipped.
- Workers check cancellation and supersession at every stage boundary.

## Alternatives considered
- **Temporal:** true durable execution. Kept as the migration path, but too much operational and learning cost now.
- **LangGraph:** adds value for LLM-driven graphs, which we deliberately avoid.
- **Prefect:** data-pipeline oriented.

## Consequences
- **Advantages:** transparent, testable, no new infrastructure.
- **Disadvantages:** we own resume semantics.
- **Risks:** creeping complexity. Revisit if we ever need human-in-the-loop waits or branching.
