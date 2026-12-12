# Runbook: review-scope demo on a real pull request

**Audience:** the project owner.
**Result:** proof that a real pull request's check shows what would be reviewed, and that a pull request can't change the rules of its own review.
**Time:** about 15 minutes.
**Related:** [check-run-demo.md](check-run-demo.md) (setup and troubleshooting), the project record's "Phase 4 plan".

No AI is called yet, so the check always ends *neutral*. Nothing here touches `main`: the demo uses its own base branch.

> **Check runs on a public repository are public.** The check shows file names, never code. Use only the invented password below.

## 1. Start everything

Do steps 1 and 2 of [check-run-demo.md](check-run-demo.md), but without the demo file, which only adds a delay:

```powershell
$env:COMPOSE_FILE = "compose.yaml;compose.github.yaml"
docker compose up --build --detach --wait
docker compose logs --follow --no-log-prefix --tail 5 worker
```

## 2. Create the two branches

In a clone of `career-intelligence-platform`, with no uncommitted changes:

```powershell
git fetch origin
git switch -c demo/base origin/main
Set-Content .ai-review.yml -Encoding ascii "version: 1`nignore:`n  - demo_ignored.py"
git add .ai-review.yml
git commit -m "Demo: review settings"
git push -u origin demo/base

git switch -c demo/scope
Set-Content demo_scope.py -Encoding ascii "password = 'invented-for-the-demo'`nprint('hello')"
Set-Content demo_ignored.py -Encoding ascii "print('ignored')"
Set-Content -LiteralPath "demo [link](x) @someone.md" -Encoding ascii "A strange file name"
Set-Content .ai-review.yml -Encoding ascii "version: 1`nenabled: false"
git add .ai-review.yml demo_scope.py demo_ignored.py "demo*.md"
git commit -m "Demo: try to switch off my own review"
git push -u origin demo/scope
```

If `.ai-review.yml` already exists on `main`, stop and adapt the demo first.

## 3. Open the pull request

Open a PR from `demo/scope` into **`demo/base`**, not `main`, and not as a draft. Don't merge it. Expect a neutral `ai-review` check with:

| Where | Expect | What it proves |
|---|---|---|
| Title | "No AI review yet: 1 file ready, 3 left out" | The PR's `enabled: false` was not obeyed |
| Settings | `.ai-review.yml` from the base commit, and "does not affect its own review" | Settings come from the base (threat T2) |
| Would be reviewed | `demo_scope.py`: 2 changed lines, whole file | Scope and context work on real data |
| Left out | `demo_ignored.py`: ignored by the repository's settings | The base branch's `ignore` applies |
| Left out | The strange name, shown literally: no link, nobody mentioned | Names are safe to display (threat T7) |
| Last line | "1 line that may contain a secret would be hidden from the AI" | Redaction works; the value isn't shown |

## 4. Check that no code is stored

```powershell
docker compose exec postgres psql -U review_agent -d review_agent -c "SELECT s.name, s.status, s.summary FROM review_stages s WHERE s.run_id = (SELECT max(id) FROM review_runs) ORDER BY s.position"
```

Expect counts and fixed words only: no code, no file names.

## 5. Clean up

Close the PR without merging, then:

```powershell
git switch main
git push origin --delete demo/scope demo/base
git branch -D demo/scope demo/base
```

Stop the relay with Ctrl+C. In the stack's terminal run `docker compose down`, then `Remove-Item Env:COMPOSE_FILE`.
