"""Unit tests for the GitHub App client, with GitHub replaced by respx (no network)."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
import respx
from pydantic import SecretStr

from review_agent.github.client import (
    API_BASE_URL,
    API_VERSION,
    DEFAULT_TIMEOUT,
    GitHubApiError,
    GitHubAppClient,
)
from tests.conftest import GitHubSettingsFactory

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
TOKEN = "ghs_" + "T" * 36


@pytest.fixture
def client(rsa_private_key_pem: str) -> Iterator[GitHubAppClient]:
    with GitHubAppClient(
        issuer="Iv23liExample",
        private_key_pem=SecretStr(rsa_private_key_pem),
        clock=lambda: NOW,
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
