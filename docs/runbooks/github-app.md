# Runbook: register the development GitHub App

**Audience:** the project owner, setting up a personal *dev* App for local development.
**Result:** a GitHub App installed on one test repository, with its webhooks relayed to your laptop and its credentials in your local `.env`.
**Time:** about 15 minutes.
**Related:** ADR-0007 (GitHub App), ADR-0016 (security baseline), the project record's "Phase 2 plan".

> Labels on GitHub's settings pages change from time to time. If one differs from what's written here, follow the meaning of the step, and update this file.

## Rules that apply throughout

- **Dev only.** This App is for development: install it on a test repository with no real or sensitive code. Webhooks pass through smee.io, a public third-party relay.
- **The private key never enters the repository.** `*.pem` is git-ignored, but store it outside the project folder anyway.
- **Least privilege.** Grant exactly the permissions below and nothing else.

## 1. Create a smee.io channel (the webhook relay)

1. Open <https://smee.io/new>. You get a URL like `https://smee.io/AbCdEf123`.
2. Keep that page open. It shows deliveries as they arrive, which is useful for debugging.

The relay forwards to your laptop only while its client is running (step 6).

## 2. Generate a webhook secret

```powershell
uv run python -c "import secrets; print(secrets.token_hex(32))"
```

Copy the 64-character output. GitHub signs every webhook with it, and our app rejects any request whose signature doesn't match (Task 3).

## 3. Register the App

GitHub → your profile picture → **Settings** → **Developer settings** → **GitHub Apps** → **New GitHub App**.

| Field | Value |
|---|---|
| GitHub App name | `review-agent-dev-<yourname>` (must be unique on GitHub; this becomes the **slug**) |
| Homepage URL | your repository URL |
| Callback URL / user authorization | leave empty (the dashboard login comes in Phase 9) |
| Webhook → Active | ✅ |
| Webhook URL | your smee.io URL from step 1 |
| Webhook secret | the secret from step 2 |
| SSL verification | Enabled |

**Repository permissions.** Set only these; leave everything else at *No access*:

| Permission | Access | Why |
|---|---|---|
| Metadata | Read-only | Mandatory for every App |
| Contents | Read-only | Fetch changed files and `.ai-review.yml` (Phase 4) |
| Pull requests | Read and write | Read PRs now; post reviews and comments later |
| Checks | Read and write | The `ai-review` check run (Phase 3) |

**Subscribe to events:** ✅ **Pull request**, ✅ **Check run**, ✅ **Issue comment**.
`installation` and `installation_repositories` aren't in this list because GitHub delivers them to every App by default.

**Where can this GitHub App be installed?** → **Only on this account**.

Click **Create GitHub App**.

## 4. Record the App ID and slug, then generate the private key

The App's settings page has a left sidebar (General, Permissions & events, Credentials, Optional features, Advanced, Install App; layout as of 2026-12):

1. **General** shows the **App ID** (a number) and the **Client ID**. Note the App ID. The Client ID isn't secret either; GitHub now also accepts it as the JWT issuer (see Phase 2 Task 5).
2. Find the **slug** from the **Public page** link: it's the last part of `github.com/apps/<slug>`, usually the App name in lowercase.
3. Open **Credentials** in the sidebar → the **Key pairs** tab → generate a key. A `.pem` file downloads.
   The other tab, **Client secrets**, is for the OAuth user-login flow (dashboard, Phase 9). It isn't needed now; don't copy one into `.env`.
4. Move it **out of Downloads and outside the project**, for example:

   ```powershell
   New-Item -ItemType Directory -Force "$env:USERPROFILE\.secrets" | Out-Null
   Move-Item "$env:USERPROFILE\Downloads\review-agent-dev-*.pem" "$env:USERPROFILE\.secrets\review-agent-dev.pem"
   ```

Treat this file like a password to every repository the App is installed on.

## 5. Install the App on your test repository

App settings page → **Install App** → your account → **Only select repositories** → choose the test repository → **Install**.

## 6. Configure your local environment

In `.env` (git-ignored; copy from `.env.example` if you don't have one):

```dotenv
GITHUB_APP_ID=<App ID>
GITHUB_APP_SLUG=<slug>
GITHUB_WEBHOOK_SECRET=<secret from step 2>
GITHUB_APP_PRIVATE_KEY_FILE=C:/Users/<you>/.secrets/review-agent-dev.pem
```

Check that the settings load. This prints only safe values:

```powershell
uv run python -c "from review_agent.settings import Settings; s = Settings(); print(s.github_app_configured, s.github_bot_login)"
```

Expected output: `True <slug>[bot]`. A validation error names what's wrong without printing the secret or the key.

Start forwarding webhooks to the local API (this needs Node.js for `npx`):

```powershell
npx smee-client --url https://smee.io/<your-channel> --target http://127.0.0.1:8000/webhooks/github
```

> Until Phase 2 Task 3 adds `/webhooks/github`, deliveries will fail with 404. That's expected. GitHub keeps them under App settings → **Advanced** → **Recent Deliveries**, where you can **Redeliver** them later.

## Rotating credentials

**Private key** (if it may have leaked, do this immediately):
1. Generate a new key (step 4, **Credentials** → **Key pairs**).
2. Point `GITHUB_APP_PRIVATE_KEY_FILE` at the new file and restart the app.
3. Delete the old key on **Credentials** → **Key pairs**. GitHub allows several keys at once, so there is no downtime.

**Webhook secret:**
1. Generate a new secret (step 2).
2. Update it in the App settings and in `.env` at the same time, then restart.
3. Deliveries sent between the two updates fail signature checks with 401. Redeliver them from **Recent Deliveries**.

## Removing the dev App

App settings → **Advanced** → **Delete GitHub App**. Then delete the `.pem` file and the `GITHUB_*` lines from `.env`.
