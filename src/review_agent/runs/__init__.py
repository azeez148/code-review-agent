"""Review runs: the lifecycle of one review of one pull request at one commit.

Responsibility:
    Model review runs and their stages, decide which state changes are legal, and
    (from later Phase 3a tasks) create, deliver, execute and recover runs.

Owns:
    ``states``: the run and stage state machines (pure functions).
    ``models``: ``review_runs``, ``review_stages`` and ``outbox_messages``.

Does not own:
    Mirroring GitHub state (``github``), webhook intake (``webhooks``), or what a
    stage actually reviews (later phases add real stages).

Boundaries:
    Every status change goes through ``states`` first; database constraints are the
    backstop, not the primary check (ADR-0006).
"""
