# ADR-0018: Angular dashboard

- **Status:** Approved (owner, 2026-11-26)
- **Date:** 2026-11-26

## Context
The dashboard shows runs, stage timelines, findings, cost and audit data, and later approval confirmation. The owner chose Angular.

## Decision
An Angular SPA, latest stable, in `frontend/` (version pinned in Phase 9 after checking angular.dev). It uses standalone components, signals, and strict TypeScript.
- **API client:** a TypeScript client generated from FastAPI's OpenAPI schema.
- **Auth:** GitHub OAuth handled by the backend, an HttpOnly same-site cookie session, and a CSRF token. No tokens in localStorage.
- **Rendering:** model output goes through Angular sanitization. `bypassSecurityTrust*` is banned by lint.
- **Hosting:** Cloudflare Pages.

## Alternatives considered
Jinja2 + HTMX (the originally recommended option for its simplicity); React + Vite.

## Consequences
- **Advantages:** a full framework (router, forms, DI, testing) that sanitizes by default.
- **Disadvantages:** a Node toolchain in CI, a second test stack, and CORS and cookie configuration across subdomains.
