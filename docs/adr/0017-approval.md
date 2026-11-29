# ADR-0017: Check-run gate first, controlled approval later

- **Status:** Approved (owner, 2026-11-26)
- **Date:** 2026-11-26

## Context
Approval is privileged, and prompt injection could push a model toward a "clean" verdict. Whether a GitHub App's APPROVE review counts toward required approving reviews is **unresolved**: community sources conflict, so it has to be tested empirically with the dev App before Phase 11.

## Decision
- **The gate:** the check run conclusion, computed by deterministic policy. Branch protection can require it.
- **Real approval** comes in Phase 11 and is:
  - off by default and opt-in at org level only;
  - bound to the exact reviewed SHA and rechecked right before submitting;
  - blocked if the review is partial or failed, required tools failed, the critic was missing, or high or critical findings remain, unless policy says otherwise;
  - **confirmed by a human in the dashboard** in v1;
  - fully audited.

## Alternatives considered
- **Automatic approval from the start:** unsafe.
- **No approval ever:** the gate alone may be enough.

## Consequences
- **Advantages:** removes the worst failure mode.
- **Disadvantages:** teams that require approvals still need a human reviewer.
