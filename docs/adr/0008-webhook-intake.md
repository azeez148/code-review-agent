# ADR-0008: Webhook intake

- **Status:** Proposed
- **Date:** 2026-11-26

## Context
GitHub expects a 2xx response within 10 seconds and does not redeliver failed deliveries automatically (both verified).

## Decision
1. Verify `X-Hub-Signature-256` with a constant-time compare; reject missing or invalid signatures.
2. Insert into `webhook_deliveries` with UNIQUE(delivery_id). Duplicates return 200.
3. Ignore events sent by our own bot.
4. In one transaction: supersede older runs, insert the run, insert the job.
5. Return 202.

A periodic reconciliation sweep compares open PR head SHAs with the last run, to recover missed deliveries.

## Alternatives considered
- **Processing inline:** breaks the 10-second limit.
- **Relying on GitHub retries:** GitHub doesn't retry.

## Consequences
- **Advantages:** fast and idempotent.
- **Disadvantages:** the sweep uses API quota.
- **Risks:** payload retention. Payloads are kept for 14 days.
