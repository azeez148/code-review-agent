# Working agreements

AI Code Review Agent: a GitHub App that reviews pull requests (FastAPI + PostgreSQL backend, Angular dashboard). This is a learning project, so explain the reasoning behind decisions, not just the code.

## Sources of truth
- `docs/project-artifact.html` is the living project record. Update it after every decision and every phase, then republish it to the same artifact URL.
- `docs/adr/` holds architecture decisions. `docs/decisions-log.md` holds the owner's answers.
- Statuses: Proposed → Under discussion → Approved → Implemented → Verified (also Deferred, Rejected). Never mark anything Implemented or Verified without evidence (merged code; commands actually run and passing).

## Workflow for every phase and feature
ANALYZE → IMPACT → COVERAGE → PLAN → IMPLEMENT → REVIEW → VERIFY
- Before each phase and task, teach the concepts it needs: simple explanation first, then senior depth, with examples from this project.
- Record every concept in the record's "Learning notes" section (`#learning`) in the same step it is taught: Simple / Deeper / In this project. Explanations given only in chat are lost.
- A plan has at most 5 small tasks. Each task names its files, acceptance criteria and tests.
- Implement only approved tasks. Discuss any scope change before making it.
- REVIEW: look for logic, security, race conditions, error handling, missing tests, and violations of module boundaries.
- VERIFY: run tests, ruff, mypy and integration checks. Report the real output. Never claim a check ran when it didn't.

## Code rules
- Every Python module has a docstring: its responsibility, what it owns, what it does not own, and its boundaries.
- Docstrings on classes and functions explain purpose, contracts, side effects and non-obvious decisions. Never restate the name.
- No empty or speculative files or modules. Create them in the phase that needs them.
- Module boundaries: only `github/` calls GitHub; only `llm/` calls model providers; services own transactions.
- Never execute PR code in api or worker processes. Never put secrets in repo config, logs or prompts.
- The LLM returns data. Application code validates it and performs every action.

## Git
- Work on feature branches off `develop`. Commit only when the owner asks.
