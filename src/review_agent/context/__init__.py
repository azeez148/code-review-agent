"""What an AI reviewer is shown of a pull request.

Responsibility:
    Turn the files to review and their contents into numbered, secret-free code that
    fits a token budget, and list what was left out.

Owns:
    Secret replacement (``secrets``), the choice and layout of code (``builder``) and
    the token estimate.

Does not own:
    Which files and lines are reviewed (``scope``), fetching contents (``github``), or
    prompts and calls to a model (Phase 5).

Boundaries:
    Pure functions with deterministic output: the same input gives the same context.
    Never stored: code is rebuilt from GitHub for each execution.
"""
