"""The AI review itself: what is asked, what it costs, and what is believed.

Responsibility:
    Turn prepared context into checked findings.

Owns:
    Paid calls and their limits (``spending``), the question (``prompt``), the form of the
    answer (``schema``) and the checks on it (``validation``).

Does not own:
    Talking to a provider (``llm``), collecting the code (``context``), or the order of
    stages and publishing (``runs``).

Boundaries:
    Never calls GitHub. ``runs`` calls this package, not the other way round.
"""
