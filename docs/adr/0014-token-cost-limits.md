# ADR-0014: Nested token and cost budgets

- **Status:** Approved (owner, 2026-12-12)
- **Date:** 2026-11-26

## Context
LLM spend scales with diff size and review depth. Abuse (fork spam, push storms) can exhaust budgets.

## Decision
- **Nested budgets:** stage within run within monthly repo cap within monthly org cap.
- **Accounting:** cost is reserved before each call and reconciled from the provider-reported usage, including cached tokens.
- **Degradation order when a budget runs out:**
  1. drop low-priority files;
  2. skip the critic's expand pass;
  3. skip the critic.
- The run is marked `partial`, with reasons recorded and shown in the check summary.
- Policy decides whether a partial run can fail or pass the gate.
- Model routing is rule-based, with no LLM router.

## Alternatives considered
Soft limits with alerts only; an LLM-based router.

## Consequences
- **Advantages:** predictable spend.
- **Disadvantages:** partial reviews.
- **Risks:** token estimates drift from actual usage. Mitigated by reconciling against reported usage.
