"""GitHub integration: the tenant entities we mirror and (Task 5) the API client.

Responsibility:
    Everything that represents or talks to GitHub.

Owns:
    ``models``: installations, repositories and pull requests as we know them.
    ``payloads``: validated shapes of GitHub's webhook objects.
    ``store``: idempotent writes to those tables.
    From Phase 2 Task 5, the App authentication and HTTP client.

Does not own:
    Webhook intake (``webhooks``), which records deliveries and calls into these
    models, or review logic, which never imports this package's client (ADR-0001).

Boundaries:
    The only package allowed to make HTTP calls to GitHub. Depends on nothing in
    ``webhooks``; dependencies point from ``webhooks`` to ``github``.
"""
