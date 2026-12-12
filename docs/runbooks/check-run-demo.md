# Runbook: check-run demo on a real pull request

**Audience:** the project owner.
**Result:** proof that a real pull request shows an `ai-review` check that follows its run.
**Time:** about 20 minutes.
**Related:** [github-app.md](github-app.md) (App setup), the project record's "Phase 3b plan".

No AI reviews anything yet, so the final result is always *neutral*.

> **Check runs on a public repository are public.** Their texts contain no code, and nothing is written to repositories outside `REVIEW_REPOSITORIES`.

## 1. Check the setup

1. `.env` contains `REVIEW_REPOSITORIES=azeez148/career-intelligence-platform` and the `GITHUB_*` settings.
2. The App's settings on GitHub → **Permissions & events** show **Checks: Read and write**.
3. The App can see the repository. This must list `azeez148/career-intelligence-platform`:

   ```powershell
   uv run python -m review_agent.github.smoke
   ```

   If it doesn't: GitHub → **Settings** → **Applications** → the App → **Configure** → add the repository.

## 2. Start everything

Stop any API or worker you started by hand first; they'd compete with these.

**Terminal 1: the stack.** The variable saves typing three `-f` options and lasts until you close this terminal. Use this terminal for every `docker compose` command below.

```powershell
$env:COMPOSE_FILE = "compose.yaml;compose.github.yaml;compose.demo.yaml"
docker compose up --build --detach --wait
docker compose logs --follow --no-log-prefix --tail 5 worker
```

Expect `worker_started`, and no `github_app_not_configured` warning.

**Terminal 2: the webhook relay.** Use your own channel, and your `API_HOST_PORT` if it isn't 8000.

```powershell
npx smee-client --url https://smee.io/<your-channel> --target http://127.0.0.1:8000/webhooks/github
```

## 3. The demo

In a clone of `career-intelligence-platform`, create a branch `demo/ai-review`, change one line of a text file and push it. **Don't merge this PR.**

| # | Do this | Expect on the PR |
|---|---|---|
| 1 | Open a PR from that branch (not as a draft) | `ai-review` in progress, "Review in progress" |
| 2 | Wait about a minute | Neutral: "No AI review yet: …" |
| 3 | Push a commit; once its check is in progress, push another | The first commit's check becomes cancelled, "Review stopped"; the second commit's check ends neutral |
| 4 | Push a commit; once its check is in progress, close the PR | That check becomes cancelled |
| 5 | Reopen the PR | A new check for the same commit, ending neutral |

Look at an older commit's check through the PR's **Commits** tab.

## 4. The database outage

1. In terminal 1, press Ctrl+C to leave the logs, then run `docker compose stop postgres`.
2. Edit the PR's title. The relay in terminal 2 prints a `503`.
3. `docker compose logs --no-log-prefix --tail 10 api` shows one line with `database_unavailable` for the webhook, and no traceback.
4. Run `docker compose start postgres`. Wait a few seconds.
5. The App's settings on GitHub → **Advanced** → the newest delivery → **Redeliver**. Terminal 2 prints `202`.

GitHub lists the delivery as successful throughout: it talks to smee.io, which always accepts. The status that matters here is the one in terminal 2.

## 5. Collect the evidence

```powershell
docker compose exec postgres psql -U review_agent -d review_agent -c "SELECT r.id, left(r.head_sha, 7) AS sha, r.status, r.outcome, r.attempt, r.github_check_run_id FROM review_runs r ORDER BY r.id DESC LIMIT 8"
```

Expect `completed` runs for steps 1, 3 and 5, one `superseded` for step 3, and one `cancelled` for step 4.

## 6. Clean up

Close the PR, delete the `demo/ai-review` branch, stop the relay with Ctrl+C, then:

```powershell
docker compose down
Remove-Item Env:COMPOSE_FILE
```

Don't add `--volumes` unless you want to lose the database. After a reset, run numbers start again from 1, and a run on a commit that was already checked could pick up its old check.

## If something is wrong

| Symptom | Likely cause |
|---|---|
| No check appears, terminal 2 is silent | The relay isn't running, or the App isn't installed on the repository |
| Terminal 2 shows `401` | The webhook secret in `.env` differs from the App's |
| `202`, but no run | Skipped: not in `REVIEW_REPOSITORIES`, a draft, a fork, or a bot author |
| Worker logs `github_request_failed` with `403` | The App lacks **Checks: Read and write**, or you haven't accepted the new permission |
| The check stays in progress | Read `docker compose logs worker` for `check_close_handled` or an error |
| `ports are not available … forbidden by its access permissions` | Windows reserved that port; `netsh interface ipv4 show excludedportrange protocol=tcp` lists them. Set the port in `.env` to a free one below 49152, such as `POSTGRES_HOST_PORT=15432`, and change the port in `DATABASE_URL` to match |
| The worker logs `Connection refused` for `rabbitmq` just after starting | Normal: RabbitMQ takes about 12 seconds to start, and the worker tries again every 3 seconds. It logs nothing when it connects, so the messages simply stop |
