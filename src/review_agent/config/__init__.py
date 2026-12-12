"""A repository's own review settings.

Responsibility:
    Read and validate ``.ai-review.yml``.

Owns:
    The file's schema, limits and defaults (``repository``).

Does not own:
    Process settings (``review_agent.settings``) or fetching the file (``github``).

Boundaries:
    Pure functions. The caller must pass the file from the base commit, never from the
    pull request's own commits, which could otherwise rewrite their own rules (threat T2).
"""
