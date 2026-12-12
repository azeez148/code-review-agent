"""Decide which files and lines of a pull request are reviewed.

Responsibility:
    Turn a comparison of two commits into the files to review, the lines a finding may
    point to, and the files skipped, each with a reason.

Owns:
    Patch parsing (``patch``) and file selection (``files``).

Does not own:
    Fetching anything (``github``), repository settings (``config``), or choosing the
    surrounding code a reviewer sees (``context``).

Boundaries:
    Pure functions: no network, no database, no file system. Paths and patches come from
    the pull request, so they are untrusted and only ever read as text.
"""
