# ADR-0011: Structured context, no vector DB

- **Status:** Proposed
- **Date:** 2026-11-26

## Context
Reviews must stay consistent across commits without stale conclusions, and token use must stay bounded.

## Decision
- Persist structured state: findings, fingerprints, last reviewed SHA, short run summaries, config snapshot.
- Always re-read source at the new head SHA. Never treat a previous AI conclusion as fact; prior findings are passed in only as hypotheses to re-check.
- No embeddings or vector DB.
- Deep mode may later use a tree-sitter or ctags symbol index.

## Alternatives considered
- **A chat transcript:** grows without bound and goes stale.
- **A vector DB:** solves a retrieval problem we haven't shown we have.

## Consequences
- **Advantages:** auditable and cheap.
- **Disadvantages:** cross-file reasoning is limited to the selected context.
- **Risks:** missed context. Mitigated by the bounded tool loop in Deep mode.
