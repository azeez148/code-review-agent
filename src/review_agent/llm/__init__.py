"""Calls to AI model providers, behind one small interface.

Responsibility:
    Send a prompt to a configured model and return validated, structured data together
    with what the call cost.

Owns:
    The provider-neutral interface (``client``), the models we know and their prices
    (``registry``), and one adapter per provider (``anthropic``, ``gemini``).

Does not own:
    What to ask or whether an answer is right (``review``, Phase 5a Task 3), or spending
    limits (Phase 5a Task 2).

Boundaries:
    The only package that calls model providers (ADR-0001, ADR-0009). It knows nothing
    about GitHub, pull requests or code review.
"""
