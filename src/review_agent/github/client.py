"""Minimal GitHub REST client for the App: only the endpoints we use.

Responsibility:
    Make authenticated HTTP calls to GitHub as the App (JWT) or as an installation
    (installation token), with explicit timeouts, size limits, the pinned API version,
    rate-limit observation, bounded retries, and errors that never contain credentials.

Owns:
    Base URL, headers, timeouts, pagination, response parsing, ``GitHubApiError``, and
    which failed calls are safe to repeat.

Does not own:
    Credential creation and caching (``github.auth``), long waits (a call gives up after
    30 seconds of waiting and the job queue takes over), or deciding what to publish
    or review. File contents are returned as bytes and never logged, stored or run.

Boundaries:
    The only module that sends HTTP requests to GitHub (ADR-0001). Tokens travel only
    in the ``Authorization`` header; the ``httpx`` logger is pinned to WARNING
    (``log.py``) because it would print request URLs.
"""

from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from datetime import datetime
from http import HTTPStatus
from time import sleep as real_sleep
from types import TracebackType
from typing import Any, Final, Literal, Self
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, SecretStr

from review_agent.github.auth import (
    Clock,
    InstallationToken,
    InstallationTokenCache,
    create_app_jwt,
    utc_now,
)
from review_agent.github.changes import ChangedFile, Comparison
from review_agent.log import get_logger
from review_agent.settings import Settings

API_BASE_URL: Final = "https://api.github.com"
# Pinned so a GitHub API change cannot silently alter responses (verified 2026-12-03).
API_VERSION: Final = "2026-03-10"
# GitHub requires a User-Agent; deliberately generic, no personal or account details.
USER_AGENT: Final = "review-agent"
DEFAULT_TIMEOUT: Final = httpx.Timeout(10.0, connect=5.0)
PER_PAGE: Final = 100
# Largest answer held in memory. File downloads set their own, much lower, limit.
MAX_RESPONSE_BYTES: Final = 20 * 1024 * 1024
# A comparison lists at most this many files, without saying that there are more.
MAX_COMPARED_FILES: Final = 300
RAW_CONTENT: Final = "application/vnd.github.raw+json"
MAX_PAGES: Final = 50  # safety stop for pagination loops
RATE_LIMIT_WARNING_FRACTION: Final = 0.1

MAX_ATTEMPTS: Final = 3
BACKOFF_S: Final = 1.0  # doubles after each attempt
# Total sleep allowed in one call. Longer waits belong to the queue, not a busy worker.
MAX_WAIT_S: Final = 30.0
# GitHub asks for at least a minute when a rate limit answer does not say how long.
UNSPECIFIED_RATE_LIMIT_WAIT_S: Final = 60.0

_TRANSIENT_STATUSES: Final = frozenset({500, 502, 503, 504})
_TRANSIENT_ERRORS: Final = (
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx.RemoteProtocolError,
)
# The request never left this process, so repeating it cannot duplicate anything.
_NEVER_SENT_ERRORS: Final = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)

# Only what we may publish today. There is deliberately no "success" (D23).
CheckConclusion = Literal["neutral", "cancelled"]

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


class ContentTooLargeError(Exception):
    """An answer was larger than the caller allowed; the download was abandoned."""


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


class _CheckRunApp(_Response):
    id: int
    client_id: str | None = None


class _CheckRunItem(_Response):
    id: int
    external_id: str | None = None
    app: _CheckRunApp | None = None


class _CheckRunsPage(_Response):
    check_runs: list[_CheckRunItem]


class _CreatedCheckRun(_Response):
    id: int


class _PullRequestHead(_Response):
    sha: str


class _PullRequestRepository(_Response):
    private: bool = True


class _PullRequestBase(_Response):
    repo: _PullRequestRepository = _PullRequestRepository()


class _PullRequestItem(_Response):
    state: str
    updated_at: datetime
    head: _PullRequestHead
    base: _PullRequestBase = _PullRequestBase()


class _ComparedFile(_Response):
    filename: str
    status: str
    sha: str | None = None
    patch: str | None = None
    previous_filename: str | None = None


class _ComparisonResponse(_Response):
    files: list[_ComparedFile] = []


@dataclass(frozen=True, slots=True)
class CheckOutput:
    """The text GitHub shows on a check; ``summary`` is Markdown, 65,535 characters at most."""

    title: str
    summary: str


@dataclass(frozen=True, slots=True)
class PullRequestState:
    """A pull request as GitHub sees it right now, not as our database remembers it.

    ``is_private`` is about the repository it belongs to, and true if GitHub does not say.
    """

    head_sha: str
    is_open: bool
    updated_at: datetime
    is_private: bool


@dataclass(frozen=True, slots=True)
class InstallationSummary:
    """One installation of the App, as GitHub reports it."""

    id: int
    account_login: str
    account_type: str
    suspended: bool


def _read_limited(response: httpx.Response, max_bytes: int) -> httpx.Response:
    """Read a streamed answer, giving up as soon as it exceeds ``max_bytes``.

    Decompressed bytes are counted, because a small download can expand enormously.
    """
    body = bytearray()
    for chunk in response.iter_bytes():
        body += chunk
        if len(body) > max_bytes:
            raise ContentTooLargeError
    # The body is already decoded, so headers describing its encoding no longer apply.
    encoding = {"content-encoding", "content-length", "transfer-encoding"}
    headers = [(k, v) for k, v in response.headers.multi_items() if k.lower() not in encoding]
    return httpx.Response(response.status_code, headers=headers, content=bytes(body))


def _is_rate_limited(response: httpx.Response) -> bool:
    """Tell a rate limit from a real "forbidden"; GitHub uses 403 for both."""
    if response.status_code == httpx.codes.TOO_MANY_REQUESTS:
        return True
    return response.status_code == httpx.codes.FORBIDDEN and (
        "retry-after" in response.headers or response.headers.get("x-ratelimit-remaining") == "0"
    )


def _may_have_been_processed(exc: GitHubApiError | httpx.TransportError) -> bool:
    """Whether GitHub might have acted on a request that failed for us."""
    if isinstance(exc, GitHubApiError):
        return exc.status_code >= httpx.codes.INTERNAL_SERVER_ERROR
    return not isinstance(exc, _NEVER_SENT_ERRORS)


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
        sleep: Callable[[float], None] = real_sleep,
    ) -> None:
        """Create a client; ``http``, ``clock`` and ``sleep`` are injectable for tests."""
        self._issuer = issuer
        self._private_key_pem = private_key_pem
        self._clock = clock
        self._sleep = sleep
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
        *,
        json: dict[str, Any] | None = None,
        idempotent: bool = True,
        accept: str = "application/vnd.github+json",
        max_bytes: int = MAX_RESPONSE_BYTES,
        missing_is_normal: bool = False,
    ) -> httpx.Response:
        """Send one call, repeating it only when that is useful and safe.

        ``idempotent=False`` marks calls that would create a second object if repeated.
        Those are repeated only when GitHub certainly did not act on the first one: it
        was never sent, or it was rejected by a rate limit. ``missing_is_normal`` keeps
        an expected 404 out of the log; it is still raised.

        Raises:
            GitHubApiError: any answer outside 2xx that was not retried away. Redirects
                count: GitHub sends one for a renamed repository.
            httpx.TransportError: no answer, after the allowed attempts.
            ContentTooLargeError: the answer exceeded ``max_bytes``.
        """
        headers = {
            "Accept": accept,
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": USER_AGENT,
            **auth,
        }
        path = httpx.URL(url).path
        waited = 0.0
        attempt = 1
        while True:
            backoff = BACKOFF_S * 2 ** (attempt - 1)
            try:
                with self._http.stream(
                    method, url, headers=headers, params=params, json=json
                ) as response:
                    if response.is_success:
                        response = _read_limited(response, max_bytes)
            except _TRANSIENT_ERRORS as exc:
                may_retry = idempotent or isinstance(exc, _NEVER_SENT_ERRORS)
                if not may_retry or attempt == MAX_ATTEMPTS or waited + backoff > MAX_WAIT_S:
                    raise
                delay, reason = backoff, type(exc).__name__
            else:
                self._observe_rate_limit(response, path)
                if response.is_success:
                    return response
                rate_limited = _is_rate_limited(response)
                may_retry = rate_limited or (
                    idempotent and response.status_code in _TRANSIENT_STATUSES
                )
                delay = max(backoff, self._requested_wait(response, rate_limited=rate_limited))
                if not may_retry or attempt == MAX_ATTEMPTS or waited + delay > MAX_WAIT_S:
                    if not (missing_is_normal and response.status_code == HTTPStatus.NOT_FOUND):
                        # Callers record only the error's type, so keep the facts here.
                        _log.warning(
                            "github_request_failed",
                            method=method,
                            path=path,
                            status=response.status_code,
                            github_request_id=response.headers.get("x-github-request-id"),
                        )
                    raise GitHubApiError(
                        response.status_code,
                        method,
                        path,
                        response.headers.get("x-github-request-id"),
                    )
                reason = str(response.status_code)
            _log.warning(
                "github_request_retried",
                method=method,
                path=path,
                attempt=attempt,
                delay_s=delay,
                reason=reason,
            )
            self._sleep(delay)
            waited += delay
            attempt += 1

    def _requested_wait(self, response: httpx.Response, *, rate_limited: bool) -> float:
        """Seconds GitHub asked us to wait; 0 when it did not ask."""
        retry_after = response.headers.get("retry-after", "")
        if retry_after.isdigit():
            return float(retry_after)
        if not rate_limited:
            return 0.0
        reset = response.headers.get("x-ratelimit-reset", "")
        if response.headers.get("x-ratelimit-remaining") == "0" and reset.isdigit():
            return max(0.0, int(reset) - self._clock().timestamp())
        return UNSPECIFIED_RATE_LIMIT_WAIT_S

    def _paginate(
        self, url: str, auth: dict[str, str], params: dict[str, Any] | None = None
    ) -> Iterator[httpx.Response]:
        """Yield each page, following GitHub's ``Link: rel="next"`` header."""
        next_url: str | None = url
        query: dict[str, Any] | None = {"per_page": PER_PAGE, **(params or {})}
        for _ in range(MAX_PAGES):
            if next_url is None:
                return
            response = self._request("GET", next_url, auth, query)
            yield response
            next_url = response.links.get("next", {}).get("url")
            query = None  # the next URL already carries its query string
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

    def get_pull_request_state(
        self, installation_id: int, repository: str, number: int
    ) -> PullRequestState:
        """Read a PR's current head commit and state, and whether its repository is private."""
        response = self._request(
            "GET", f"/repos/{repository}/pulls/{number}", self._installation_auth(installation_id)
        )
        parsed = _PullRequestItem.model_validate(response.json())
        return PullRequestState(
            head_sha=parsed.head.sha,
            is_open=parsed.state == "open",
            updated_at=parsed.updated_at,
            is_private=parsed.base.repo.private,
        )

    def compare_commits(
        self, installation_id: int, repository: str, base_sha: str, head_sha: str
    ) -> Comparison:
        """List what changed on the way to ``head_sha`` since it left ``base_sha``.

        Commits are fixed, so the answer never changes. The PR's own file list would:
        it always describes the latest push.
        """
        response = self._request(
            "GET",
            f"/repos/{repository}/compare/{base_sha}...{head_sha}",
            self._installation_auth(installation_id),
            {"per_page": 1},  # limits the commits, which we ignore; not the files
        )
        files = _ComparisonResponse.model_validate(response.json()).files
        return Comparison(
            files=tuple(
                ChangedFile(
                    path=file.filename,
                    status=file.status,
                    blob_sha=file.sha,
                    patch=file.patch,
                    previous_path=file.previous_filename,
                )
                for file in files
            ),
            truncated=len(files) >= MAX_COMPARED_FILES,
        )

    def read_blob(
        self, installation_id: int, repository: str, blob_sha: str, *, max_bytes: int
    ) -> bytes | None:
        """Read file content by its Git blob ID, or ``None`` if there is no such blob.

        Unlike a path, a blob ID always means the same content, and cannot lead through
        a symlink to another file.

        Raises:
            ContentTooLargeError: if the content exceeds ``max_bytes``.
        """
        response = self._read_raw(
            installation_id, f"/repos/{repository}/git/blobs/{blob_sha}", None, max_bytes
        )
        return None if response is None else response.content

    def read_file(
        self, installation_id: int, repository: str, path: str, *, ref: str, max_bytes: int
    ) -> bytes | None:
        """Read one file by path at commit ``ref``, or ``None`` if it is not there.

        Follows symlinks within the repository, so use it only for commits we trust.

        Raises:
            ContentTooLargeError: if the content exceeds ``max_bytes``.
        """
        response = self._read_raw(
            installation_id, f"/repos/{repository}/contents/{quote(path)}", {"ref": ref}, max_bytes
        )
        # For a directory or submodule GitHub ignores the raw format and describes it.
        if response is None or not response.headers.get("content-type", "").startswith(RAW_CONTENT):
            return None
        return response.content

    def _read_raw(
        self, installation_id: int, url: str, params: dict[str, Any] | None, max_bytes: int
    ) -> httpx.Response | None:
        try:
            return self._request(
                "GET",
                url,
                self._installation_auth(installation_id),
                params,
                accept=RAW_CONTENT,
                max_bytes=max_bytes,
                missing_is_normal=True,
            )
        except GitHubApiError as exc:
            if exc.status_code == HTTPStatus.NOT_FOUND:
                return None
            raise

    def ensure_check_run(
        self,
        installation_id: int,
        repository: str,
        *,
        name: str,
        head_sha: str,
        external_id: str,
        output: CheckOutput,
    ) -> int:
        """Return the ID of our check with this ``external_id``, creating it if absent.

        A new check starts "in progress"; an existing one is returned unchanged. When a
        create fails without a clear answer, GitHub may still have made the check, so we
        look once more but never create again here. The caller's next attempt looks first.

        Not safe for two concurrent callers with the same ``external_id``: the run lease
        guarantees there is only one.
        """
        existing = self.find_check_run(
            installation_id, repository, name=name, head_sha=head_sha, external_id=external_id
        )
        if existing is not None:
            return existing
        try:
            response = self._request(
                "POST",
                f"/repos/{repository}/check-runs",
                self._installation_auth(installation_id),
                json={
                    "name": name,
                    "head_sha": head_sha,
                    "external_id": external_id,
                    "status": "in_progress",
                    "output": asdict(output),
                },
                idempotent=False,
            )
        except (GitHubApiError, httpx.TransportError) as exc:
            if not _may_have_been_processed(exc):
                raise
            try:
                created = self.find_check_run(
                    installation_id,
                    repository,
                    name=name,
                    head_sha=head_sha,
                    external_id=external_id,
                )
            except (GitHubApiError, httpx.TransportError):
                created = None  # the original failure is the one worth reporting
            if created is None:
                raise
            return created
        return _CreatedCheckRun.model_validate(response.json()).id

    def complete_check_run(
        self,
        installation_id: int,
        repository: str,
        check_run_id: int,
        *,
        conclusion: CheckConclusion,
        output: CheckOutput,
    ) -> None:
        """Finish a check with a result; repeating the call leaves the same state."""
        self._request(
            "PATCH",
            f"/repos/{repository}/check-runs/{check_run_id}",
            self._installation_auth(installation_id),
            json={"status": "completed", "conclusion": conclusion, "output": asdict(output)},
        )

    def find_check_run(
        self, installation_id: int, repository: str, *, name: str, head_sha: str, external_id: str
    ) -> int | None:
        """Return the ID of our check with this ``external_id``, or ``None``."""
        pages = self._paginate(
            f"/repos/{repository}/commits/{head_sha}/check-runs",
            self._installation_auth(installation_id),
            # "all": the default shows only the latest check per name, hiding older runs.
            {"check_name": name, "filter": "all"},
        )
        for page in pages:
            for item in _CheckRunsPage.model_validate(page.json()).check_runs:
                if item.external_id == external_id and self._is_our_app(item.app):
                    return item.id
        return None

    def _is_our_app(self, app: _CheckRunApp | None) -> bool:
        """Compare with our issuer, which is either the App ID or the client ID.

        ``client_id`` is optional in GitHub's schema. If it is missing we trust the
        ``external_id`` match: rejecting it would create a duplicate check every time.
        """
        if app is None:
            return False
        if self._issuer.isdigit():
            return str(app.id) == self._issuer
        return app.client_id is None or app.client_id == self._issuer
