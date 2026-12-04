"""Builders for GitHub webhook payloads used in tests.

Shapes follow GitHub's documented webhook schemas, trimmed to the fields our models
read plus a few realistic extras (which the models must ignore). Not real captured
data: no user content or tokens.
"""

from typing import Any

INSTALLATION_ID = 98765
ACCOUNT = {"id": 5001, "login": "acme", "type": "Organization", "site_admin": False}
BASE_REPO = {"id": 2001, "full_name": "acme/widgets", "private": True}
FORK_REPO = {"id": 7777, "full_name": "stranger/widgets", "private": False}


def installation_object(suspended_at: str | None = None) -> dict[str, Any]:
    return {
        "id": INSTALLATION_ID,
        "account": ACCOUNT,
        "repository_selection": "selected",
        "suspended_at": suspended_at,
        "permissions": {"pull_requests": "write", "contents": "read"},
    }


def installation_event(
    action: str = "created",
    repositories: list[dict[str, Any]] | None = None,
    suspended_at: str | None = None,
) -> dict[str, Any]:
    return {
        "action": action,
        "installation": installation_object(suspended_at),
        "repositories": [BASE_REPO] if repositories is None else repositories,
        "sender": {"login": "acme-admin", "type": "User"},
    }


def installation_repositories_event(
    added: list[dict[str, Any]] | None = None, removed: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    return {
        "action": "added" if added else "removed",
        "installation": installation_object(),
        "repository_selection": "selected",
        "repositories_added": added or [],
        "repositories_removed": removed or [],
        "sender": {"login": "acme-admin", "type": "User"},
    }


def pull_request_event(
    *,
    action: str = "opened",
    number: int = 7,
    head_sha: str = "b" * 40,
    updated_at: str = "2026-12-03T10:00:00Z",
    state: str = "open",
    draft: bool = False,
    merged: bool = False,
    head_repo: dict[str, Any] | None = BASE_REPO,
    author: dict[str, Any] | None = None,
    installation_id: int = INSTALLATION_ID,
) -> dict[str, Any]:
    return {
        "action": action,
        "number": number,
        "installation": {"id": installation_id, "node_id": "MDIz"},
        "repository": {**BASE_REPO, "default_branch": "main"},
        "sender": {"login": "octocat", "type": "User"},
        "pull_request": {
            "id": 300000 + number,
            "number": number,
            "state": state,
            "draft": draft,
            "merged": merged,
            "title": "Add widgets",
            "body": "PAYLOAD-CONTENT-MARKER",
            "updated_at": updated_at,
            "user": author or {"id": 42, "login": "octocat", "type": "User"},
            "base": {"ref": "main", "sha": "a" * 40, "repo": BASE_REPO},
            "head": {"ref": "feature", "sha": head_sha, "repo": head_repo},
        },
    }
