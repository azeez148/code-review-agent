# ADR-0012: Findings anchored to changed code

- **Status:** Approved (owner, 2026-12-12)
- **Date:** 2026-11-26

## Context
Users expect comments on their change, not on legacy code. GitHub inline comments target lines in the PR diff, and file-level comments are possible with `subject_type: file` (verified).

## Decision
- Compute an eligible-line set: the right-side lines inside hunks.
- A finding must anchor to an eligible line. If the root cause is in unchanged code, it anchors to the changed line that triggers it.
- Otherwise the finding goes in the summary only. In Phase 5a it is recorded as rejected and not shown: without a place in the change, we can't check its quote. Phase 5b decides from the recorded ones whether a summary list is worth it.
- Validation rejects any other anchor, so the AI cannot silently expand the review's scope.
- Unchanged code can still be read as context.

## Alternatives considered
Allowing findings anywhere (noisy); only anchoring to exact changed lines (loses valid cross-code findings).

## Consequences
- **Advantages:** predictable scope.
- **Disadvantages:** some real issues end up only in the summary.
