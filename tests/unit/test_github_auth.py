"""Unit tests for App JWT creation and the installation-token cache."""

import threading
import time
from datetime import UTC, datetime, timedelta

import jwt
from cryptography.hazmat.primitives import serialization
from pydantic import SecretStr

from review_agent.github.auth import (
    InstallationToken,
    InstallationTokenCache,
    create_app_jwt,
)

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def public_key(private_pem: str) -> str:
    key = serialization.load_pem_private_key(private_pem.encode(), password=None)
    return (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )


def test_jwt_follows_githubs_rules(rsa_private_key_pem: str) -> None:
    token = create_app_jwt("Iv23liExample", rsa_private_key_pem, NOW)

    assert jwt.get_unverified_header(token)["alg"] == "RS256"
    claims = jwt.decode(
        token,
        public_key(rsa_private_key_pem),
        algorithms=["RS256"],
        options={"verify_exp": False, "verify_iat": False},
    )
    assert claims["iss"] == "Iv23liExample"
    assert claims["iat"] == int((NOW - timedelta(seconds=60)).timestamp())  # clock drift
    assert claims["exp"] == int((NOW + timedelta(minutes=9)).timestamp())  # < 10 min limit


def test_jwt_cannot_be_verified_with_another_key(rsa_private_key_pem: str) -> None:
    from cryptography.hazmat.primitives.asymmetric import rsa

    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other_public = other.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    token = create_app_jwt("123", rsa_private_key_pem, NOW)

    try:
        jwt.decode(token, other_public, algorithms=["RS256"], options={"verify_exp": False})
    except jwt.InvalidSignatureError:
        return
    raise AssertionError("a JWT must not verify with a different public key")


class FakeClock:
    """A clock tests can move forward by assigning ``now``."""

    def __init__(self, now: datetime) -> None:
        """Start the clock at ``now``."""
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def token_expiring_at(expires_at: datetime, value: str = "ghs_test") -> InstallationToken:
    return InstallationToken(token=SecretStr(value), expires_at=expires_at)


def test_cache_reuses_a_fresh_token() -> None:
    calls: list[int] = []
    clock = FakeClock(NOW)

    def fetch(installation_id: int) -> InstallationToken:
        calls.append(installation_id)
        return token_expiring_at(NOW + timedelta(hours=1))

    cache = InstallationTokenCache(fetch, clock)
    cache.get(1)
    cache.get(1)

    assert calls == [1]


def test_cache_refreshes_five_minutes_before_expiry() -> None:
    calls: list[int] = []
    clock = FakeClock(NOW)

    def fetch(installation_id: int) -> InstallationToken:
        calls.append(installation_id)
        return token_expiring_at(clock.now + timedelta(hours=1), f"ghs_{len(calls)}")

    cache = InstallationTokenCache(fetch, clock)
    cache.get(1)
    clock.now = NOW + timedelta(minutes=54)  # 6 minutes left: still fresh
    assert cache.get(1).token.get_secret_value() == "ghs_1"
    clock.now = NOW + timedelta(minutes=56)  # 4 minutes left: refresh

    assert cache.get(1).token.get_secret_value() == "ghs_2"
    assert calls == [1, 1]


def test_cache_keeps_installations_separate() -> None:
    cache = InstallationTokenCache(
        lambda iid: token_expiring_at(NOW + timedelta(hours=1), f"ghs_{iid}"), FakeClock(NOW)
    )

    assert cache.get(1).token.get_secret_value() == "ghs_1"
    assert cache.get(2).token.get_secret_value() == "ghs_2"


def test_concurrent_requests_mint_only_one_token() -> None:
    calls: list[int] = []
    start = threading.Barrier(8)

    def slow_fetch(installation_id: int) -> InstallationToken:
        calls.append(installation_id)
        time.sleep(0.05)  # widen the window in which a racing thread could also fetch
        return token_expiring_at(NOW + timedelta(hours=1))

    cache = InstallationTokenCache(slow_fetch, FakeClock(NOW))

    def worker() -> None:
        start.wait()
        cache.get(1)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert calls == [1]


def test_token_value_is_hidden_in_repr() -> None:
    token = token_expiring_at(NOW, "ghs_supersecretvalue")

    assert "ghs_supersecretvalue" not in repr(token)
