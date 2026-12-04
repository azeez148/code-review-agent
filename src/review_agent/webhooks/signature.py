"""Verify that a webhook delivery was signed by GitHub with our shared secret.

Responsibility:
    Decide whether ``X-Hub-Signature-256`` is a valid HMAC-SHA256 of the raw body.

Owns:
    The signature format and the constant-time comparison.

Does not own:
    Reading the body or choosing the HTTP response (``webhooks.router``).

Boundaries:
    Pure function, no I/O. It must run on the exact raw bytes received, before any
    parsing: re-serialised JSON would never match the signature.
"""

import hashlib
import hmac
from typing import Final

SIGNATURE_HEADER: Final = "X-Hub-Signature-256"
_PREFIX: Final = "sha256="


def compute_signature(secret: str, body: bytes) -> str:
    """Return the header value GitHub would send for ``body``: ``sha256=<hex digest>``."""
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return _PREFIX + digest


def is_valid_signature(secret: str, body: bytes, header_value: str | None) -> bool:
    """Return whether ``header_value`` is GitHub's signature of ``body`` under ``secret``.

    The comparison is constant-time (``hmac.compare_digest``), so response timing does
    not reveal how many leading characters of a forged signature were correct. A
    missing header, a wrong prefix or non-ASCII content is simply invalid.
    """
    if not header_value or not header_value.startswith(_PREFIX):
        return False
    try:
        received = header_value.encode("ascii")
    except UnicodeEncodeError:
        return False
    expected = compute_signature(secret, body).encode("ascii")
    return hmac.compare_digest(expected, received)
