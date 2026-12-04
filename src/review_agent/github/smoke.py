"""Smoke check against the real GitHub App: run by the owner, never in CI.

Responsibility:
    Prove end to end that the configured App credentials work: sign a JWT, list the
    App's installations, mint an installation token, and list each installation's
    repositories.

Owns:
    The ``python -m review_agent.github.smoke`` command and its human-readable output.

Does not own:
    Any client logic (``github.client``).

Boundaries:
    Calls the real GitHub API with the owner's credentials, so it is never run by
    tests. Prints only non-secret facts (IDs, logins, repository names), never tokens.
    Exit codes: 0 success, 1 GitHub error, 2 not configured.
"""

import sys

from review_agent.github.client import GitHubApiError, GitHubAppClient
from review_agent.settings import get_settings


def _write(line: str) -> None:
    sys.stdout.write(line + "\n")


def main() -> int:
    """Run the smoke check and return a process exit code."""
    settings = get_settings()
    if not settings.github_app_configured:
        _write("GitHub App is not configured. See docs/runbooks/github-app.md.")
        return 2

    issuer_kind = "client ID" if settings.github_app_client_id else "App ID"
    try:
        with GitHubAppClient.from_settings(settings) as client:
            installations = client.list_installations()
            _write(f"OK: authenticated as the App (JWT issuer: {issuer_kind}).")
            _write(f"Installations: {len(installations)}")
            for installation in installations:
                repos = client.list_installation_repositories(installation.id)
                suspended = " (suspended)" if installation.suspended else ""
                _write(
                    f"- installation {installation.id}: {installation.account_login} "
                    f"({installation.account_type}){suspended}, "
                    f"{len(repos)} repositories: {', '.join(repos) or '-'}"
                )
    except GitHubApiError as exc:
        _write(f"FAILED: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
