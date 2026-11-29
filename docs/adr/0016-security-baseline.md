# ADR-0016: Security baseline

- **Status:** Approved (owner, 2026-11-26)
- **Date:** 2026-11-26

## Context
The product processes untrusted code and sends it to third-party LLM providers. The full threat model is in `docs/project-artifact.html#security`.

## Decision
1. PR code is never executed in api or worker processes (see ADR-0013).
2. `.ai-review.yml` is read from the **base** branch. Repo config can only tighten settings or choose within org bounds.
3. Secret-like strings are redacted before prompts, and model output is scanned before publishing.
4. Model markdown is sanitized: images stripped, only github.com links allowed, `@` and `#` references escaped.
5. Every tenant query is scoped by `installation_id`, with isolation tests. RLS is evaluated in Phase 10.
6. No custom provider endpoints in repo config. Org endpoints go through an allowlist and block private IP ranges.
7. Untrusted content in prompts is delimited and declared as data.

## Consequences
Some convenience features (BYOK, custom endpoints, tool execution) are blocked until their prerequisites exist.
