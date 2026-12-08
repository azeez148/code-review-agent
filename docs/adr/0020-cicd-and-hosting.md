# ADR-0020: CI/CD with GitHub Actions; hosting

- **Status:** Approved (owner, 2026-11-26): GitHub Actions; hosting option A with a portability requirement
- **Date:** 2026-11-26

## Context
The owner chose GitHub Actions and proposed a Hostinger VPS, or Render for the backend with Postgres on Hostinger, plus Cloudflare for the frontend.

## Decision
**CI** runs on every PR:
- ruff, mypy --strict, pytest against a Postgres service container;
- Docker build and dependency audit;
- Angular lint, test and build (added in Phase 9).

**CD** runs on merge to `main`:
1. Build an image and push it to GHCR, tagged with the commit SHA.
2. Deploy to `staging`.
3. Deploy to `production` after a manual approval in the GitHub Environment, using the **same image**.
4. The Angular build deploys to Cloudflare Pages via wrangler.

**Migrations** follow expand → migrate → contract, so a rollback is just a redeploy of the previous image.

**Hosting options:**
- **A (recommended): Hostinger VPS** with Docker Compose running caddy, api, worker and postgres. Postgres is not exposed publicly. Nightly `pg_dump` goes off-site, with tested restores. Hardening: firewall, SSH keys only, unattended upgrades.
- **B′: Render** web and worker services with **Render Postgres** in the same region.
- **Rejected: Render compute with a Hostinger database.** Every query would cross the public internet, Postgres would be exposed publicly, there would be two failure domains, and the database would still be self-managed.

**Portability requirement (owner, 2026-11-26):** option A is chosen, but moving to another host must not need code changes.
- **Config:** all runtime config comes from environment variables (`DATABASE_URL`, secrets, public URLs). Nothing in the code knows about the host.
- **Artifacts:** a single OCI image runs `api`, `worker` or `migrate` depending on its command, on any container host.
- **Deploy step:** CD is one job selected by a `DEPLOY_TARGET` environment variable (`vps-ssh` now; `render` or others later). The build and test jobs stay unchanged.
- **Database:** only standard Postgres features. Backups use `pg_dump`, so data can move to a managed Postgres.
- **Frontend:** the API base URL is set at build time, so the frontend can move independently.

**Secrets:** CI holds only deploy credentials. Runtime secrets live only on the server.

## Timing (owner decision, 2026-12-01)
The first staging deploy is a separate phase, done only after all development phases are complete. Until then, development receives webhooks through smee.io and runs locally.
- **Consequence:** problems that only appear on the real host (TLS, proxies, file permissions, memory) surface late.
- **Mitigation:** keep the image and Compose setup identical to what staging will run, and keep the CI Compose smoke test.

## Consequences
- **Option A:** we own patching and backups. In exchange we get full Docker control for the Phase 8 sandbox (gVisor).
