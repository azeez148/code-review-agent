# ADR-0007: GitHub App integration

- **Status:** Proposed
- **Date:** 2026-11-26

## Context
We need per-repository access chosen by org admins, short-lived credentials, a bot identity, and check runs.

## Decision
A GitHub App. Installation tokens are minted from an App JWT and cached until shortly before they expire (they last one hour; verified).
- **Permissions requested:** Metadata read, Contents read, Pull requests write, Checks write.
- **Events subscribed:** `pull_request`, `check_run`, `issue_comment`, `installation`, `installation_repositories`.
- Separate Apps for dev, staging and production.

## Client implementation (owner decision, 2026-12-01)
A thin client of our own on `httpx`, with `PyJWT` + `cryptography` for the App JWT. It covers only the endpoints we use, with explicit timeouts, and tokens are never logged.
- Rejected: `githubkit` (complete and typed, but a large dependency for a handful of calls).
- Not used yet: `httpx2` (first release May 2026; revisit when it matures).

**JWT issuer (verified in GitHub's docs, 2026-12-03):** the `iss` claim may be the App ID or the client ID, and the client ID is recommended. We use `GITHUB_APP_CLIENT_ID` when set and fall back to the App ID. Claims: RS256, `iat` backdated 60 s, `exp` ≤ 10 minutes (we use 9). API version header pinned to `2026-03-10`.

`installation` and `installation_repositories` events are delivered to every GitHub App by default (verified in GitHub's webhook docs, 2026-12-01), so they need no subscription.

## Alternatives considered
- **Personal access token:** tied to a user, too broad, long-lived.
- **OAuth App:** acts as a user and cannot create check runs. The check-run API is only available to GitHub Apps (verified).

## Consequences
- **Advantages:** least privilege and per-installation tokens.
- **Disadvantages:** managing the App private key.
- **Risks:** key theft. Mitigated by keeping the key only on the server, never in the analyzer sandbox, with rotation documented.
- **Follow-ups:** before Phase 6, verify which permission covers PR conversation comments, `issue_comment` events and `resolveReviewThread`.
