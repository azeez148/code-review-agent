# ADR-0005: Message broker with a transactional outbox

- **Status:** Approved (owner, 2026-11-26): broker + outbox, with RabbitMQ + Dramatiq confirmed.
- **Date:** 2026-11-26
- **Supersedes:** the earlier proposal of a custom Postgres jobs table

## Context
Review jobs run for minutes, must survive worker crashes, must not run twice concurrently for the same run, and must be enqueued reliably whenever a run is created. The owner chose a dedicated message broker over a Postgres-backed queue.

## Decision
**Broker: RabbitMQ with Dramatiq as the worker library.**
- **Queues:** durable quorum queues, messages acknowledged only after processing.
- **Dramatiq:** fits sync code (ADR-0004), retries with exponential backoff and a max retry count, moves exhausted messages to a dead-letter queue, and enforces per-actor time limits.
- **Messages** carry only IDs (`run_id`), never code or secrets. Workers load state from Postgres.

**Transactional outbox:**
1. In the same Postgres transaction that creates or supersedes a run, insert a row into `outbox_messages` (id, topic, payload JSONB, created_at, published_at, attempts, last_error).
2. An `outbox-relay` process claims unpublished rows with `SELECT ... FOR UPDATE SKIP LOCKED`, publishes them with RabbitMQ publisher confirms, then sets `published_at`.
3. Delivery is **at-least-once**, so duplicates are possible. Consumers must be idempotent.

**Postgres stays the source of truth for workflow state:**
- `review_runs` holds lease_owner, lease_expires_at and attempt.
- A worker takes the lease with a conditional UPDATE. A duplicate message finds the lease held, or the run already finished, and is acknowledged without doing anything.
- All stage writes are fenced on `lease_owner`. Fencing is still required with a broker.

**Recovery sweep:** runs stuck in `queued` or `running` with an expired lease get a new outbox row.

**Redis is not used.** Dramatiq needs no result backend here. Revisit only for shared rate limiting.

## Alternatives considered
- **Redis as the broker:** simpler to run, but persistence depends on AOF/RDB configuration, and Redis-based queues commonly rely on visibility timeouts that interact badly with multi-minute jobs. A good choice for caching, a weaker one as the durable source of jobs.
- **Celery:** larger surface and configuration. Long tasks need careful `acks_late` and visibility-timeout tuning.
- **Postgres jobs table (previous proposal):** no broker and atomic enqueue. Not chosen by the owner.

## Consequences
- **Advantages:**
  - a real broker with routing, a dead-letter queue and a management UI;
  - industry-standard patterns (outbox, at-least-once delivery, idempotent consumers) worth learning;
  - scales to many consumers.
- **Disadvantages:**
  - two extra moving parts: the RabbitMQ service and the outbox-relay process;
  - RabbitMQ needs persistence, monitoring and backups of its definitions;
  - more failure modes to test.
- **Risks:**
  - RabbitMQ's consumer delivery-acknowledgement timeout must exceed the longest review. Verified 2026-12-08: 30 minutes (RabbitMQ 4.4.1 and its docs); our job limit is 15 minutes, and a test compares the two.
  - Relay lag delays reviews. Mitigated by a short poll interval or LISTEN/NOTIFY.
- **Follow-ups:**
  - Compose gains `rabbitmq` and `outbox-relay` services.
  - Phase 3 tests cover a crash between commit and publish, duplicate delivery, and redelivery after a worker crash.
