"""Unit tests for the GitHub App client, with GitHub replaced by respx (no network)."""

import gzip
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
import respx
from pydantic import SecretStr

from review_agent.github.changes import ChangedFile, Comparison
from review_agent.github.client import (
    API_BASE_URL,
    API_VERSION,
    DEFAULT_TIMEOUT,
    CheckOutput,
    ContentTooLargeError,
    GitHubApiError,
    GitHubAppClient,
    PullRequestState,
)
from tests.conftest import GitHubSettingsFactory

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
TOKEN = "ghs_" + "T" * 36
REPO = "acme/widgets"
SHA = "a" * 40
RUN_ID = "0b0e7c1e-run"
CHECKS_PATH = f"/repos/{REPO}/check-runs"
LOOKUP_PATH = f"/repos/{REPO}/commits/{SHA}/check-runs"
OUTPUT = CheckOutput(title="Review", summary="In progress")
OUR_CHECK = {"id": 7, "external_id": RUN_ID, "app": {"id": 1, "client_id": "Iv23liExample"}}


@pytest.fixture
def sleeps() -> list[float]:
    """Delays the client asked for, recorded instead of slept."""
    return []


@pytest.fixture
def client(rsa_private_key_pem: str, sleeps: list[float]) -> Iterator[GitHubAppClient]:
    with GitHubAppClient(
        issuer="Iv23liExample",
        private_key_pem=SecretStr(rsa_private_key_pem),
        clock=lambda: NOW,
        sleep=sleeps.append,
    ) as github:
        yield github


def token_route(router: respx.MockRouter, installation_id: int = 98765) -> respx.Route:
    return router.post(f"/app/installations/{installation_id}/access_tokens").respond(
        201,
        json={
            "token": TOKEN,
            "expires_at": (NOW + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        },
    )


@pytest.fixture
def github() -> Iterator[respx.MockRouter]:
    with respx.mock(base_url=API_BASE_URL, assert_all_called=False) as router:
        yield router


def test_app_calls_send_a_jwt_and_the_pinned_headers(
    client: GitHubAppClient, github: respx.MockRouter
) -> None:
    route = github.get("/app/installations").respond(
        200,
        json=[{"id": 98765, "account": {"login": "acme", "type": "Organization"}}],
    )

    installations = client.list_installations()

    assert [(i.id, i.account_login, i.suspended) for i in installations] == [(98765, "acme", False)]
    request = route.calls.last.request
    scheme, token = request.headers["Authorization"].split(" ", 1)
    assert scheme == "Bearer"
    assert jwt.decode(token, options={"verify_signature": False})["iss"] == "Iv23liExample"
    assert request.headers["X-GitHub-Api-Version"] == API_VERSION
    assert request.headers["User-Agent"] == "review-agent"
    assert request.headers["Accept"] == "application/vnd.github+json"


def test_installation_calls_use_a_cached_installation_token(
    client: GitHubAppClient, github: respx.MockRouter
) -> None:
    tokens = token_route(github)
    repos = github.get("/installation/repositories").respond(
        200, json={"total_count": 1, "repositories": [{"full_name": "acme/widgets"}]}
    )

    assert client.list_installation_repositories(98765) == ["acme/widgets"]
    assert client.list_installation_repositories(98765) == ["acme/widgets"]

    assert tokens.call_count == 1  # minted once, reused
    assert repos.calls.last.request.headers["Authorization"] == f"Bearer {TOKEN}"


def test_pagination_follows_the_link_header(
    client: GitHubAppClient, github: respx.MockRouter
) -> None:
    next_url = f"{API_BASE_URL}/app/installations?per_page=100&page=2"
    github.get("/app/installations", params={"page": "2"}).respond(
        200, json=[{"id": 2, "account": {"login": "b", "type": "User"}}]
    )
    github.get("/app/installations").respond(
        200,
        json=[{"id": 1, "account": {"login": "a", "type": "User"}}],
        headers={"Link": f'<{next_url}>; rel="next"'},
    )

    assert [i.id for i in client.list_installations()] == [1, 2]


def test_errors_carry_status_and_request_id_but_no_credentials(
    client: GitHubAppClient, github: respx.MockRouter
) -> None:
    github.post("/app/installations/98765/access_tokens").respond(
        401,
        json={"message": "Bad credentials"},
        headers={"x-github-request-id": "ABCD:1234"},
    )

    with pytest.raises(GitHubApiError) as excinfo:
        client.installation_token(98765)

    message = str(excinfo.value)
    assert excinfo.value.status_code == 401
    assert "ABCD:1234" in message
    assert "Bearer" not in message
    assert "eyJ" not in message  # no JWT fragment


def test_low_rate_limit_is_logged_without_the_token(
    client: GitHubAppClient, github: respx.MockRouter, capsys: pytest.CaptureFixture[str]
) -> None:
    from review_agent.log import configure_logging
    from review_agent.settings import LogFormat, Settings

    configure_logging(
        Settings(_env_file=None, database_url="postgresql://u:p@h/db", log_format=LogFormat.JSON)
    )
    token_route(github)
    github.get("/installation/repositories").respond(
        200,
        json={"repositories": []},
        headers={"x-ratelimit-remaining": "40", "x-ratelimit-limit": "5000"},
    )

    client.list_installation_repositories(98765)

    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.strip()]
    warning = next(line for line in lines if line["event"] == "github_rate_limit_low")
    assert warning["remaining"] == 40
    assert TOKEN not in json.dumps(lines)


def test_default_client_has_explicit_timeouts() -> None:
    assert DEFAULT_TIMEOUT.connect == 5.0
    assert DEFAULT_TIMEOUT.read == 10.0


def test_timeouts_surface_as_httpx_errors(
    client: GitHubAppClient, github: respx.MockRouter
) -> None:
    github.get("/app/installations").mock(side_effect=httpx.ConnectTimeout("timed out"))

    with pytest.raises(httpx.ConnectTimeout):
        client.list_installations()


def test_from_settings_prefers_the_client_id(github_settings: GitHubSettingsFactory) -> None:
    with GitHubAppClient.from_settings(
        github_settings(github_app_client_id="Iv23liExample")
    ) as client:
        assert client._issuer == "Iv23liExample"
    with GitHubAppClient.from_settings(github_settings()) as client:
        assert client._issuer == "4242"  # falls back to the App ID


def test_from_settings_refuses_an_unconfigured_app() -> None:
    from review_agent.settings import Settings

    with pytest.raises(ValueError, match="not configured"):
        GitHubAppClient.from_settings(
            Settings(_env_file=None, database_url="postgresql://u:p@h/db")
        )


# --- retries ------------------------------------------------------------------


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(500),
        httpx.Response(503),
        httpx.ReadTimeout("slow"),
        httpx.ConnectError("refused"),
        httpx.RemoteProtocolError("disconnected"),
    ],
    ids=repr,
)
def test_transient_failures_are_retried(
    client: GitHubAppClient,
    github: respx.MockRouter,
    sleeps: list[float],
    failure: httpx.Response | Exception,
) -> None:
    route = github.get("/app/installations").mock(
        side_effect=[failure, failure, httpx.Response(200, json=[])]
    )

    assert client.list_installations() == []
    assert route.call_count == 3
    assert sleeps == [1.0, 2.0]


def test_retries_stop_after_three_attempts(
    client: GitHubAppClient, github: respx.MockRouter
) -> None:
    route = github.get("/app/installations").respond(502)

    with pytest.raises(GitHubApiError) as excinfo:
        client.list_installations()

    assert excinfo.value.status_code == 502
    assert route.call_count == 3


@pytest.mark.parametrize("status", [301, 401, 403, 404, 422])
def test_permanent_answers_fail_at_once(
    client: GitHubAppClient, github: respx.MockRouter, sleeps: list[float], status: int
) -> None:
    route = github.get("/app/installations").respond(
        status, headers={"x-ratelimit-remaining": "4000"}
    )

    with pytest.raises(GitHubApiError):
        client.list_installations()

    assert route.call_count == 1
    assert sleeps == []


@pytest.mark.parametrize(
    ("status", "headers", "delay"),
    [
        (429, {"retry-after": "7"}, 7.0),
        (403, {"retry-after": "30"}, 30.0),
        (503, {"retry-after": "5"}, 5.0),
        (
            403,
            {
                "x-ratelimit-remaining": "0",
                "x-ratelimit-reset": str(int(NOW.timestamp()) + 12),
            },
            12.0,
        ),
    ],
)
def test_short_waits_requested_by_github_are_respected(
    client: GitHubAppClient,
    github: respx.MockRouter,
    sleeps: list[float],
    status: int,
    headers: dict[str, str],
    delay: float,
) -> None:
    github.get("/app/installations").mock(
        side_effect=[httpx.Response(status, headers=headers), httpx.Response(200, json=[])]
    )

    client.list_installations()

    assert sleeps == [delay]


@pytest.mark.parametrize("headers", [{"retry-after": "31"}, {}], ids=["too-long", "unspecified"])
def test_long_rate_limits_are_left_to_the_queue(
    client: GitHubAppClient,
    github: respx.MockRouter,
    sleeps: list[float],
    headers: dict[str, str],
) -> None:
    github.get("/app/installations").respond(429, headers=headers)

    with pytest.raises(GitHubApiError):
        client.list_installations()

    assert sleeps == []


def test_the_wait_limit_covers_the_whole_call(
    client: GitHubAppClient, github: respx.MockRouter, sleeps: list[float]
) -> None:
    github.get("/app/installations").respond(429, headers={"retry-after": "20"})

    with pytest.raises(GitHubApiError):
        client.list_installations()

    assert sleeps == [20.0]  # a second 20 s wait would pass the 30 s total


def test_retries_are_logged_without_credentials(
    client: GitHubAppClient, github: respx.MockRouter, capsys: pytest.CaptureFixture[str]
) -> None:
    from review_agent.log import configure_logging
    from review_agent.settings import LogFormat, Settings

    configure_logging(
        Settings(_env_file=None, database_url="postgresql://u:p@h/db", log_format=LogFormat.JSON)
    )
    token_route(github)
    github.get("/installation/repositories").mock(
        side_effect=[httpx.Response(502), httpx.Response(200, json={"repositories": []})]
    )

    client.list_installation_repositories(98765)

    output = capsys.readouterr().out
    lines = [json.loads(x) for x in output.splitlines() if x.strip()]
    retried = next(line for line in lines if line["event"] == "github_request_retried")
    assert retried["reason"] == "502"
    assert TOKEN not in output
    assert "Bearer" not in output


# --- check runs ---------------------------------------------------------------


def ensure(client: GitHubAppClient) -> int:
    return client.ensure_check_run(
        98765, REPO, name="ai-review", head_sha=SHA, external_id=RUN_ID, output=OUTPUT
    )


def found(*checks: dict[str, object]) -> httpx.Response:
    return httpx.Response(200, json={"total_count": len(checks), "check_runs": list(checks)})


def test_a_missing_check_is_created_in_progress(
    client: GitHubAppClient, github: respx.MockRouter
) -> None:
    token_route(github)
    lookup = github.get(LOOKUP_PATH).mock(return_value=found())
    create = github.post(CHECKS_PATH).respond(201, json={"id": 7})

    assert ensure(client) == 7

    query = lookup.calls.last.request.url.params
    assert (query["check_name"], query["filter"]) == ("ai-review", "all")
    assert json.loads(create.calls.last.request.content) == {
        "name": "ai-review",
        "head_sha": SHA,
        "external_id": RUN_ID,
        "status": "in_progress",
        "output": {"title": "Review", "summary": "In progress"},
    }


def test_an_existing_check_is_reused(client: GitHubAppClient, github: respx.MockRouter) -> None:
    token_route(github)
    other_run = {**OUR_CHECK, "id": 6, "external_id": "another-run"}
    github.get(LOOKUP_PATH).mock(return_value=found(other_run, OUR_CHECK))
    create = github.post(CHECKS_PATH).respond(201, json={"id": 99})

    assert ensure(client) == 7
    assert not create.called


@pytest.mark.parametrize(
    ("issuer", "app", "ours"),
    [
        ("Iv23liExample", {"id": 1, "client_id": "Iv23liExample"}, True),
        ("Iv23liExample", {"id": 1}, True),
        ("Iv23liExample", {"id": 1, "client_id": "Iv23liOther"}, False),
        ("4242", {"id": 4242, "client_id": "Iv23liExample"}, True),
        ("4242", {"id": 1}, False),
        ("4242", None, False),
    ],
)
def test_only_our_own_apps_checks_are_reused(
    rsa_private_key_pem: str,
    github: respx.MockRouter,
    issuer: str,
    app: dict[str, object] | None,
    ours: bool,
) -> None:
    token_route(github)
    github.get(LOOKUP_PATH).mock(return_value=found({**OUR_CHECK, "app": app}))
    create = github.post(CHECKS_PATH).respond(201, json={"id": 99})

    with GitHubAppClient(
        issuer=issuer, private_key_pem=SecretStr(rsa_private_key_pem), clock=lambda: NOW
    ) as client:
        assert ensure(client) == (7 if ours else 99)

    assert create.called is not ours


UNCLEAR = [httpx.ReadTimeout("slow"), httpx.Response(502)]


@pytest.mark.parametrize("failure", UNCLEAR, ids=repr)
def test_an_unclear_create_is_found_not_repeated(
    client: GitHubAppClient, github: respx.MockRouter, failure: httpx.Response | Exception
) -> None:
    token_route(github)
    github.get(LOOKUP_PATH).mock(side_effect=[found(), found(OUR_CHECK)])
    create = github.post(CHECKS_PATH).mock(side_effect=[failure])

    assert ensure(client) == 7
    assert create.call_count == 1


@pytest.mark.parametrize("second_lookup", [found(), httpx.Response(404)], ids=["absent", "error"])
def test_an_unclear_create_that_is_not_found_raises_the_original_error(
    client: GitHubAppClient, github: respx.MockRouter, second_lookup: httpx.Response
) -> None:
    token_route(github)
    github.get(LOOKUP_PATH).mock(side_effect=[found(), second_lookup])
    create = github.post(CHECKS_PATH).mock(side_effect=[httpx.ReadTimeout("slow")])

    with pytest.raises(httpx.ReadTimeout):
        ensure(client)

    assert create.call_count == 1


@pytest.mark.parametrize(
    "failure",
    [httpx.ConnectTimeout("no route"), httpx.Response(403, headers={"retry-after": "3"})],
    ids=repr,
)
def test_a_create_github_never_acted_on_is_repeated(
    client: GitHubAppClient, github: respx.MockRouter, failure: httpx.Response | Exception
) -> None:
    token_route(github)
    lookup = github.get(LOOKUP_PATH).mock(return_value=found())
    create = github.post(CHECKS_PATH).mock(
        side_effect=[failure, httpx.Response(201, json={"id": 7})]
    )

    assert ensure(client) == 7
    assert create.call_count == 2
    assert lookup.call_count == 1


def test_a_refused_create_is_not_looked_up_again(
    client: GitHubAppClient, github: respx.MockRouter
) -> None:
    token_route(github)
    lookup = github.get(LOOKUP_PATH).mock(return_value=found())
    github.post(CHECKS_PATH).respond(422)

    with pytest.raises(GitHubApiError):
        ensure(client)

    assert lookup.call_count == 1


def test_completing_a_check_sends_the_result_and_is_retried(
    client: GitHubAppClient, github: respx.MockRouter
) -> None:
    token_route(github)
    update = github.patch(f"{CHECKS_PATH}/7").mock(
        side_effect=[httpx.ReadTimeout("slow"), httpx.Response(200, json={"id": 7})]
    )

    client.complete_check_run(98765, REPO, 7, conclusion="neutral", output=OUTPUT)

    assert update.call_count == 2
    assert json.loads(update.calls.last.request.content) == {
        "status": "completed",
        "conclusion": "neutral",
        "output": {"title": "Review", "summary": "In progress"},
    }


@pytest.mark.parametrize(("state", "is_open"), [("open", True), ("closed", False)])
@pytest.mark.parametrize(
    ("repository", "is_private"),
    [
        ({"base": {"repo": {"private": False}}}, False),
        ({"base": {"repo": {"private": True}}}, True),
        ({"base": {"repo": {}}}, True),  # not knowing must never count as public
        ({}, True),
        # The fork that the code comes from says nothing about the repository.
        ({"head": {"sha": SHA, "repo": {"private": False}}}, True),
    ],
)
def test_pull_request_state_is_read_from_github(
    client: GitHubAppClient,
    github: respx.MockRouter,
    state: str,
    is_open: bool,
    repository: dict[str, object],
    is_private: bool,
) -> None:
    token_route(github)
    pr = {"state": state, "head": {"sha": SHA}, "updated_at": "2026-12-03T12:00:00Z"}
    github.get(f"/repos/{REPO}/pulls/5").respond(200, json=pr | repository)

    assert client.get_pull_request_state(98765, REPO, 5) == PullRequestState(
        SHA, is_open, NOW, is_private
    )


# --- reading code -------------------------------------------------------------

BASE = "c" * 40
BLOB = "d" * 40
COMPARE_PATH = f"/repos/{REPO}/compare/{BASE}...{SHA}"
BLOB_PATH = f"/repos/{REPO}/git/blobs/{BLOB}"
CONFIG_PATH = f"/repos/{REPO}/contents/.ai-review.yml"
RAW = {"content-type": "application/vnd.github.raw+json; charset=utf-8"}


def read_blob(client: GitHubAppClient, max_bytes: int = 100) -> bytes | None:
    return client.read_blob(98765, REPO, BLOB, max_bytes=max_bytes)


def read_config(client: GitHubAppClient) -> bytes | None:
    return client.read_file(98765, REPO, ".ai-review.yml", ref=BASE, max_bytes=100)


def test_comparison_lists_changed_files(client: GitHubAppClient, github: respx.MockRouter) -> None:
    token_route(github)
    github.get(COMPARE_PATH).respond(
        200,
        json={
            "files": [
                {"filename": "a.py", "status": "modified", "sha": BLOB, "patch": "@@ -1 +1 @@"},
                {"filename": "logo.png", "status": "added", "sha": BLOB},
                {
                    "filename": "new.py",
                    "status": "renamed",
                    "sha": None,
                    "previous_filename": "old.py",
                },
            ]
        },
    )

    assert client.compare_commits(98765, REPO, BASE, SHA) == Comparison(
        files=(
            ChangedFile("a.py", "modified", BLOB, "@@ -1 +1 @@", None),
            ChangedFile("logo.png", "added", BLOB, None, None),
            ChangedFile("new.py", "renamed", None, None, "old.py"),
        ),
        truncated=False,
    )


@pytest.mark.parametrize(("count", "truncated"), [(299, False), (300, True)])
def test_comparison_at_githubs_file_limit_counts_as_truncated(
    client: GitHubAppClient, github: respx.MockRouter, count: int, truncated: bool
) -> None:
    token_route(github)
    files = [{"filename": f"{i}.py", "status": "added"} for i in range(count)]
    github.get(COMPARE_PATH).respond(200, json={"files": files})

    assert client.compare_commits(98765, REPO, BASE, SHA).truncated is truncated


def test_comparison_of_an_unknown_commit_is_an_error(
    client: GitHubAppClient, github: respx.MockRouter
) -> None:
    token_route(github)
    github.get(COMPARE_PATH).respond(404)

    with pytest.raises(GitHubApiError):
        client.compare_commits(98765, REPO, BASE, SHA)


def test_blob_is_read_byte_for_byte(client: GitHubAppClient, github: respx.MockRouter) -> None:
    token_route(github)
    content = b"\xef\xbb\xbfx = '\xff'\r\n"
    route = github.get(BLOB_PATH).respond(200, content=content)

    assert read_blob(client) == content
    assert route.calls.last.request.headers["accept"] == "application/vnd.github.raw+json"


@pytest.mark.parametrize(("size", "allowed"), [(100, True), (101, False)])
def test_blob_size_is_limited(
    client: GitHubAppClient, github: respx.MockRouter, size: int, allowed: bool
) -> None:
    token_route(github)
    route = github.get(BLOB_PATH).respond(200, content=b"x" * size)

    if allowed:
        assert read_blob(client) == b"x" * size
    else:
        with pytest.raises(ContentTooLargeError):
            read_blob(client)
    assert route.call_count == 1  # too large is not a reason to retry


class CountingStream(httpx.SyncByteStream):
    """An endless body without a declared length; counts what was taken from it."""

    def __init__(self) -> None:
        """Start with nothing sent."""
        self.sent = 0

    def __iter__(self) -> Iterator[bytes]:
        """Send 10 bytes at a time, forever."""
        while True:
            self.sent += 10
            yield b"x" * 10


def test_an_endless_download_is_abandoned_at_the_limit(
    client: GitHubAppClient, github: respx.MockRouter
) -> None:
    token_route(github)
    stream = CountingStream()
    github.get(BLOB_PATH).mock(return_value=httpx.Response(200, stream=stream))

    with pytest.raises(ContentTooLargeError):
        read_blob(client)

    assert stream.sent == 110


def test_the_limit_counts_decompressed_bytes(
    client: GitHubAppClient, github: respx.MockRouter
) -> None:
    token_route(github)
    bomb = gzip.compress(b"x" * 10_000)
    assert len(bomb) < 100
    github.get(BLOB_PATH).mock(
        side_effect=lambda _request: httpx.Response(
            200, headers={"content-encoding": "gzip"}, content=bomb
        )
    )

    with pytest.raises(ContentTooLargeError):
        read_blob(client)
    assert read_blob(client, max_bytes=10_000) == b"x" * 10_000


def test_file_is_read_at_the_given_commit(
    client: GitHubAppClient, github: respx.MockRouter
) -> None:
    token_route(github)
    route = github.get(CONFIG_PATH).respond(200, content=b"version: 1\n", headers=RAW)

    assert read_config(client) == b"version: 1\n"
    assert route.calls.last.request.url.params["ref"] == BASE


def test_missing_content_is_none_and_not_logged_as_a_failure(
    client: GitHubAppClient, github: respx.MockRouter, capsys: pytest.CaptureFixture[str]
) -> None:
    from review_agent.log import configure_logging
    from review_agent.settings import LogFormat, Settings

    configure_logging(
        Settings(_env_file=None, database_url="postgresql://u:p@h/db", log_format=LogFormat.JSON)
    )
    token_route(github)
    github.get(CONFIG_PATH).respond(404)
    github.get(BLOB_PATH).respond(404)

    assert read_config(client) is None
    assert read_blob(client) is None
    assert "github_request_failed" not in capsys.readouterr().out


def test_a_directory_is_not_mistaken_for_a_file(
    client: GitHubAppClient, github: respx.MockRouter
) -> None:
    token_route(github)
    github.get(CONFIG_PATH).respond(200, json=[{"name": "x"}])

    assert read_config(client) is None


def test_other_failures_while_reading_are_errors(
    client: GitHubAppClient, github: respx.MockRouter
) -> None:
    token_route(github)
    github.get(BLOB_PATH).respond(403)

    with pytest.raises(GitHubApiError):
        read_blob(client)


def test_a_download_that_breaks_halfway_is_retried(
    client: GitHubAppClient, github: respx.MockRouter
) -> None:
    class Broken(httpx.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            yield b"half"
            raise httpx.ReadError("reset")

    token_route(github)
    github.get(BLOB_PATH).mock(
        side_effect=[httpx.Response(200, stream=Broken()), httpx.Response(200, content=b"whole")]
    )

    assert read_blob(client) == b"whole"
