"""Minimal GitHub REST client for the App: only the endpoints we use.

Responsibility:
    Make authenticated HTTP calls to GitHub as the App (JWT) or as an installation
    (installation token), with explicit timeouts, the pinned API version, rate-limit
    observation, and errors that never contain credentials.

Owns:
    Base URL, headers, timeouts, pagination, response parsing, ``GitHubApiError``.

Does not own:
    Credential creation and caching (``github.auth``), or retries and backoff, which
    arrive with the job queue in Phase 3.

Boundaries:
    The only module that sends HTTP requests to GitHub (ADR-0001). Tokens travel only
    in the ``Authorization`` header; the ``httpx`` logger is pinned to WARNING
    (``log.py``) because it would print request URLs.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from types import TracebackType
from typing import Any, Final, Self

import httpx
from pydantic import BaseModel, ConfigDict, SecretStr

from review_agent.github.auth import (
    Clock,
    InstallationToken,
    InstallationTokenCache,
    create_app_jwt,
    utc_now,
)
from review_agent.log import get_logger
from review_agent.settings import Settings

API_BASE_URL: Final = "https://api.github.com"
# Pinned so a GitHub API change cannot silently alter responses (verified 2026-12-03).
API_VERSION: Final = "2026-03-10"
# GitHub requires a User-Agent; deliberately generic, no personal or account details.
USER_AGENT: Final = "review-agent"
DEFAULT_TIMEOUT: Final = httpx.Timeout(10.0, connect=5.0)
PER_PAGE: Final = 100
MAX_PAGES: Final = 50  # safety stop for pagination loops
RATE_LIMIT_WARNING_FRACTION: Final = 0.1

_log = get_logger(__name__)


class GitHubApiError(Exception):
    """GitHub answered with an error status.

    The message names the method, path, status and GitHub's request ID (useful for
    GitHub support, not secret). It never includes headers, tokens or response bodies.
    """

    def __init__(self, status_code: int, method: str, path: str, request_id: str | None) -> None:
        """Describe a failed call without any credential material."""
        self.status_code = status_code
        self.request_id = request_id
        super().__init__(
            f"GitHub API {method} {path} returned {status_code} (request id {request_id})"
        )


class _Response(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class _Account(_Response):
    login: str
    type: str


class _InstallationItem(_Response):
    id: int
    account: _Account
    suspended_at: datetime | None = None


class _TokenResponse(_Response):
    token: str
    expires_at: datetime


class _RepositoryItem(_Response):
    full_name: str


class _RepositoriesPage(_Response):
    repositories: list[_RepositoryItem]


@dataclass(frozen=True, slots=True)
class InstallationSummary:
    """One installation of the App, as GitHub reports it."""

    id: int
    account_login: str
    account_type: str
    suspended: bool


class GitHubAppClient:
    """Calls GitHub as the App or as one of its installations.

    Use as a context manager, or call ``close()``, to release the HTTP connection pool.
    """

    def __init__(
        self,
        *,
        issuer: str,
        private_key_pem: SecretStr,
        http: httpx.Client | None = None,
        clock: Clock = utc_now,
    ) -> None:
        """Create a client; ``http`` and ``clock`` are injectable for tests."""
        self._issuer = issuer
        self._private_key_pem = private_key_pem
        self._clock = clock
        self._http = http or httpx.Client(base_url=API_BASE_URL, timeout=DEFAULT_TIMEOUT)
        self._tokens = InstallationTokenCache(self._create_installation_token, clock)

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        """Build a client from configured settings.

        Raises:
            ValueError: if the GitHub App is not configured.
        """
        issuer = settings.github_jwt_issuer
        if issuer is None:
            msg = "GitHub App is not configured (see docs/runbooks/github-app.md)"
            raise ValueError(msg)
        return cls(issuer=issuer, private_key_pem=settings.github_app_private_key_pem())

    def __enter__(self) -> Self:
        """Return the client itself."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the HTTP connection pool."""
        self.close()

    def close(self) -> None:
        """Release the HTTP connection pool."""
        self._http.close()

    # --- authentication -------------------------------------------------------

    def _app_auth(self) -> dict[str, str]:
        token = create_app_jwt(
            self._issuer, self._private_key_pem.get_secret_value(), self._clock()
        )
        return {"Authorization": f"Bearer {token}"}

    def _installation_auth(self, installation_id: int) -> dict[str, str]:
        token = self.installation_token(installation_id).token.get_secret_value()
        return {"Authorization": f"Bearer {token}"}

    def installation_token(self, installation_id: int) -> InstallationToken:
        """Return a cached installation token, minting a new one when needed."""
        return self._tokens.get(installation_id)

    def _create_installation_token(self, installation_id: int) -> InstallationToken:
        response = self._request(
            "POST", f"/app/installations/{installation_id}/access_tokens", self._app_auth()
        )
        parsed = _TokenResponse.model_validate(response.json())
        return InstallationToken(token=SecretStr(parsed.token), expires_at=parsed.expires_at)

    # --- HTTP -----------------------------------------------------------------

    def _request(
        self,
        method: str,
        url: str,
        auth: dict[str, str],
        params: dict[str, Any] | None = None,
    ) -> httpx.Response:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": USER_AGENT,
            **auth,
        }
        response = self._http.request(method, url, headers=headers, params=params)
        path = response.request.url.path
        self._observe_rate_limit(response, path)
        if response.is_error:
            raise GitHubApiError(
                response.status_code, method, path, response.headers.get("x-github-request-id")
            )
        return response

    def _paginate(self, url: str, auth: dict[str, str]) -> Iterator[httpx.Response]:
        """Yield each page, following GitHub's ``Link: rel="next"`` header."""
        next_url: str | None = url
        params: dict[str, Any] | None = {"per_page": PER_PAGE}
        for _ in range(MAX_PAGES):
            if next_url is None:
                return
            response = self._request("GET", next_url, auth, params)
            yield response
            next_url = response.links.get("next", {}).get("url")
            params = None  # the next URL already carries its query string
        _log.warning("github_pagination_stopped", url_path=httpx.URL(url).path, pages=MAX_PAGES)

    @staticmethod
    def _observe_rate_limit(response: httpx.Response, path: str) -> None:
        remaining = response.headers.get("x-ratelimit-remaining")
        limit = response.headers.get("x-ratelimit-limit")
        if remaining is None or limit is None or not remaining.isdigit() or not limit.isdigit():
            return
        if int(remaining) < int(limit) * RATE_LIMIT_WARNING_FRACTION:
            _log.warning(
                "github_rate_limit_low",
                path=path,
                remaining=int(remaining),
                limit=int(limit),
                reset=response.headers.get("x-ratelimit-reset"),
            )

    # --- endpoints ------------------------------------------------------------

    def list_installations(self) -> list[InstallationSummary]:
        """List every installation of the App (authenticated as the App)."""
        installations: list[InstallationSummary] = []
        for page in self._paginate("/app/installations", self._app_auth()):
            for item in page.json():
                parsed = _InstallationItem.model_validate(item)
                installations.append(
                    InstallationSummary(
                        id=parsed.id,
                        account_login=parsed.account.login,
                        account_type=parsed.account.type,
                        suspended=parsed.suspended_at is not None,
                    )
                )
        return installations

    def list_installation_repositories(self, installation_id: int) -> list[str]:
        """Full names of the repositories an installation granted (as that installation)."""
        names: list[str] = []
        auth = self._installation_auth(installation_id)
        for page in self._paginate("/installation/repositories", auth):
            parsed = _RepositoriesPage.model_validate(page.json())
            names.extend(repo.full_name for repo in parsed.repositories)
        return names
