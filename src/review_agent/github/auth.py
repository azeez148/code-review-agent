"""GitHub App authentication: App JWTs and a thread-safe installation-token cache.

Responsibility:
    Produce the short-lived credentials the App uses: an RS256 JWT proving "I am the
    App", and per-installation access tokens reused until shortly before they expire.

Owns:
    JWT claims and timing (backdating, lifetime), the refresh margin, and the cache.

Does not own:
    HTTP calls (``github.client`` supplies the fetch function) or where the private
    key comes from (``settings``).

Boundaries:
    Tokens are ``SecretStr`` and must never be logged or put in exception messages.
    The clock is injectable so tests can move time instead of waiting.
"""

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

import jwt
from pydantic import SecretStr

# GitHub rejects a JWT whose iat is in the future by *its* clock; backdating absorbs
# small clock drift (GitHub's own recommendation). exp must be <= 10 minutes ahead;
# 9 minutes leaves room for drift in the other direction.
JWT_BACKDATE: Final = timedelta(seconds=60)
JWT_LIFETIME: Final = timedelta(minutes=9)

# Installation tokens last 1 hour; refresh early so one never expires mid-review.
TOKEN_REFRESH_MARGIN: Final = timedelta(minutes=5)

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    """Current time in UTC (the default clock)."""
    return datetime.now(UTC)


def create_app_jwt(issuer: str, private_key_pem: str, now: datetime) -> str:
    """Return an RS256-signed App JWT valid from ``now - 60s`` to ``now + 9min``.

    Args:
        issuer: The App's client ID (recommended by GitHub) or App ID.
        private_key_pem: The App's RSA private key in PEM form.
        now: Current time; injectable for tests.
    """
    claims = {
        "iat": int((now - JWT_BACKDATE).timestamp()),
        "exp": int((now + JWT_LIFETIME).timestamp()),
        "iss": issuer,
    }
    return jwt.encode(claims, private_key_pem, algorithm="RS256")


@dataclass(frozen=True, slots=True)
class InstallationToken:
    """An installation access token and when GitHub says it expires."""

    token: SecretStr
    expires_at: datetime

    def is_fresh(self, now: datetime) -> bool:
        """Whether the token is still valid for at least the refresh margin."""
        return self.expires_at - now > TOKEN_REFRESH_MARGIN


class InstallationTokenCache:
    """Reuse installation tokens across threads, fetching at most once per refresh.

    A fresh cached token is returned without locking. Otherwise the lock is taken and
    the cache checked again ("double-checked"): when several threads find the token
    missing at the same moment, only the first fetches; the rest reuse its result.
    One lock serialises refreshes for all installations; refreshes are rare (hourly
    per installation), so contention is not a concern at our scale.
    """

    def __init__(self, fetch: Callable[[int], InstallationToken], clock: Clock = utc_now) -> None:
        """Create a cache that calls ``fetch(installation_id)`` to mint new tokens."""
        self._fetch = fetch
        self._clock = clock
        self._tokens: dict[int, InstallationToken] = {}
        self._lock = threading.Lock()

    def get(self, installation_id: int) -> InstallationToken:
        """Return a token valid for at least ``TOKEN_REFRESH_MARGIN``, fetching if needed."""
        token = self._tokens.get(installation_id)
        if token is not None and token.is_fresh(self._clock()):
            return token
        with self._lock:
            token = self._tokens.get(installation_id)
            if token is None or not token.is_fresh(self._clock()):
                token = self._fetch(installation_id)
                self._tokens[installation_id] = token
            return token
