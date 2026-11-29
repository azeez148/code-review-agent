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

## Alternatives considered
- **Personal access token:** tied to a user, too broad, long-lived.
- **OAuth App:** acts as a user and cannot create check runs. The check-run API is only available to GitHub Apps (verified).

## Consequences
- **Advantages:** least privilege and per-installation tokens.
- **Disadvantages:** managing the App private key.
- **Risks:** key theft. Mitigated by keeping the key only on the server, never in the analyzer sandbox, with rotation documented.
- **Follow-ups:** before Phase 6, verify which permission covers PR conversation comments, `issue_comment` events and `resolveReviewThread`.
