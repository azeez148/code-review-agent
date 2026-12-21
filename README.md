# code-review-agent

An AI code review agent for GitHub pull requests. It is a GitHub App, built with FastAPI and PostgreSQL, and a learning project that records the reasoning behind each decision.

**Status:** Phase 5a. It reviews the changed Python, TypeScript and JavaScript code of a pull request and shows its findings in a check named `ai-review`. The check is always *neutral*: it never approves or blocks anything. Planned: inline comments, tracking findings across commits, a second AI that checks the first, and a dashboard. The [project record](docs/project-artifact.html) has the roadmap and what has been verified.

## How it works

1. GitHub sends a webhook. The **API** verifies it, stores it and creates a review run.
2. The **relay** passes the run to RabbitMQ, and a **worker** picks it up.
3. The worker reads the settings (`.ai-review.yml` from the base branch), selects the changed code, and hides lines that look like secrets.
4. It asks an AI, then checks every finding against the code. Findings with invented quotes or lines outside the change are dropped.
5. It publishes the rest. Code from pull requests is never executed or stored.

Only repositories on an explicit list are reviewed. Without an AI key, checks show only what a review would cover.

## Run it locally

You need Docker and [uv](https://docs.astral.sh/uv/).

```
docker compose up --build --wait   # API, worker, relay, PostgreSQL, RabbitMQ; no GitHub
curl http://127.0.0.1:8000/readyz
```

To review real pull requests, copy `.env.example` to `.env`, then follow the runbooks for the [GitHub App](docs/runbooks/github-app.md) and the [first AI reviews](docs/runbooks/ai-review-demo.md). Read there which company receives the code.

## Develop

```
uv sync
uv run pytest                      # needs Docker; add -m "not integration" to run without it
uv run ruff check
uv run ruff format --check
uv run mypy
```

## Documentation
- [Project record](docs/project-artifact.html): vision, architecture, threat model, roadmap and current status (open it in a browser)
- [Architecture decision records](docs/adr/)
- [Decisions log](docs/decisions-log.md): open questions and the owner's answers
- [Runbooks](docs/runbooks/): setup and demos, step by step
- [Working agreements](CLAUDE.md)
