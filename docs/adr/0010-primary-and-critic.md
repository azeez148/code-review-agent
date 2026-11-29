# ADR-0010: Primary reviewer plus bounded critic

- **Status:** Proposed
- **Date:** 2026-11-26

## Context
A single model produces false positives. A second model can filter them, but it doubles cost and latency, and its benefit has not been measured.

## Decision
The primary reviewer produces candidates. A deterministic validator runs. Then the critic makes **one batched call** in one of these modes:
- **verify:** confirm or reject only;
- **verify-and-filter** (the default): confirm, reject, adjust severity or location, merge duplicates;
- **verify-and-expand:** adds at most N "missed" findings, which get deterministic validation only. There is no second critic pass, so loops are impossible.

The critic sees the code and the evidence, not the primary's reasoning. A different model or provider is preferred for independence. Whether to keep the critic is decided by eval data in Phase 7.

## Alternatives considered
Single model only; self-reflection by the same model; a debate loop (unbounded and costly).

## Consequences
- **Advantages:** higher precision, which has to be proven.
- **Disadvantages:** roughly double cost and latency in Standard mode.
- **Risks:** correlated errors between models of the same family.
