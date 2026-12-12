# Decisions log

Owner decisions on open questions. Each entry links to its ADR. "Open" means no answer yet.

| # | Question | Recommendation | Answer | Date | ADR |
|---|---|---|---|---|---|
| D1 | C1: Deployment and tenancy model | Own repos first, then a private-beta SaaS; multi-tenant-ready data model | **Approved as recommended** | 2026-11-26 | 0019 |
| D2 | LLM keys: platform or BYOK | Platform keys now, BYOK later | **Approved as recommended** | 2026-11-26 | 0019 |
| D3 | C2: Untrusted code execution | Never in api or worker; sandboxed analyzers that don't execute code, from Phase 8 | **Approved as recommended** | 2026-11-26 | 0013, 0016 |
| D4 | C3: Config trust source | `.ai-review.yml` from the base branch | **Approved as recommended** | 2026-11-26 | 0016 |
| D5 | C4: Gate semantics | Required check run; human-confirmed approval later | **Approved as recommended** | 2026-11-26 | 0017 |
| D6 | C5: Code privacy stance | Decide the provider data-retention stance before the private beta | **Approved as recommended** (decision itself due before the beta) | 2026-11-26 | 0019 |
| D7 | Job queue | Custom Postgres jobs table (fallback: Procrastinate) | **Message broker + transactional outbox** (owner's choice) | 2026-11-26 | 0005 |
| D7a | Which broker | RabbitMQ + Dramatiq (Redis not used) | **RabbitMQ + Dramatiq confirmed** | 2026-11-26 | 0005 |
| D8 | DB access | Sync SQLAlchemy | **Sync** | 2026-11-26 | 0004 |
| D9 | Hosting | A: Hostinger VPS + Cloudflare Pages | **A, and hosting must stay portable** (deploy target swappable via config) | 2026-11-26 | 0020 |
| D10 | MVP languages | Python + TypeScript/JavaScript | **Approved as recommended** | 2026-11-26 | |
| D11 | LLM providers | Anthropic + one OpenAI-compatible adapter | **Anthropic first; OpenAI, Gemini and others must be supported and selectable through configuration** | 2026-11-26 | 0009 |
| D12 | Frontend | Angular | **Angular, latest stable** | 2026-11-26 | 0018 |
| D13 | CI/CD | GitHub Actions | **GitHub Actions** | 2026-11-26 | 0020 |
| D14 | Staging deploy timing | Split into Phase 2b | **Split out, and done only after all development work is complete** (dev uses smee.io until then) | 2026-12-01 | 0020 |
| D15 | GitHub API client library | Thin own client on httpx + PyJWT | **Approved as recommended** (githubkit and httpx2 not used) | 2026-12-01 | 0007 |
| D16 | Who registers the dev GitHub App | Owner, following the runbook | **Owner**, with a test repository | 2026-12-01 | 0007 |
| D17 | Domain for staging | Needed for staging only | **Later**, decided with the staging deploy | 2026-12-01 | 0020 |
| D18 | Phase 2 plan | Five tasks (see the project record) | **Approved** | 2026-12-01 | |
| D19 | Split Phase 3 | 3a durable run pipeline, 3b first check run | **Approved** | 2026-12-04 | 0005, 0006 |
| D20 | Run policy defaults | Drafts wait until ready for review; forks need the manual trigger (Phase 6); bot authors skipped; closing a PR cancels its runs | **Approved as recommended** (configurable later) | 2026-12-04 | 0016 |
| D21 | Repository for check runs (3b) | A throwaway test repository rather than `ssms-backend-fastapi` | **`azeez148/career-intelligence-platform`** | 2026-12-08 | |
| D22 | Phase 3b plan | Five tasks (see the project record) | **Approved** | 2026-12-08 | |
| D23 | Placeholder check result | Neutral, not success | **Neutral** | 2026-12-08 | 0017 |
| D24 | Phase 4 plan | Five tasks (see the project record) | **Approved** | 2026-12-11 | 0011, 0012 |
| D25 | Phase 4 defaults | Invalid `.ai-review.yml`: use the defaults and say so in the check. Limits per run: 50 files, 256 KB per file, about 60,000 tokens | **Approved as recommended** | 2026-12-11 | 0014, 0016 |
