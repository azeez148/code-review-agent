"""Webhook intake: authenticate, deduplicate and record GitHub deliveries.

Responsibility:
    Turn an HTTP delivery from GitHub into a recorded, processed (or ignored) event.

Owns:
    ``models``: the ``webhook_deliveries`` table. From Task 3, signature checking
    and the endpoint; from Task 4, event parsing and handlers.

Does not own:
    The GitHub entities themselves (``github.models``) or any outbound GitHub call:
    intake must answer within GitHub's 10-second limit (ADR-0008).

Boundaries:
    Nothing from a delivery is trusted or stored before its signature is verified.
"""
