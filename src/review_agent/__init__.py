"""AI code review agent: a GitHub App that reviews pull requests.

Responsibility:
    Root package. Holds the application's modules: settings, database, web app,
    and, in later phases, webhooks, runs, review, findings and GitHub publishing.

Owns:
    Nothing directly. Each subpackage owns its own concern, as documented in
    ``docs/project-artifact.html#architecture``.

Boundaries:
    Only ``github/`` calls GitHub and only ``llm/`` calls model providers
    (ADR-0001). PR code is never executed inside this package (ADR-0016).
"""
