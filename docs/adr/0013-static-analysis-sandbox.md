# ADR-0013: Static analysis in a credential-free sandbox

- **Status:** Approved (owner, 2026-11-26)
- **Date:** 2026-11-26

## Context
Many linters execute repository-controlled code: ESLint JS configs, mypy and pytest plugins, and `npm install` scripts. A worker that holds the GitHub App key must never run them.

## Decision
- **Phase 8, initial tool set:** only tools that don't execute repo code: ruff, semgrep with our own rules, gitleaks, and osv-scanner on lockfiles. Each runs with a forced config that ignores repo-defined plugins.
- **Isolation:** tools run in a separate container with no credentials and no network, a read-only root FS, CPU, memory and time limits, and a disposable workdir. gVisor (`runsc`) is used where available.
- **Normalization:** results are normalized into a `ToolFinding` through a tool registry, with one adapter per tool.
- **Deferred:** type checkers and dependency installs.

## Alternatives considered
- **Running tools in the worker:** risks credential theft.
- **Hosted sandboxes:** viable later.

## Consequences
- **Advantages:** removes the biggest exfiltration path.
- **Disadvantages:** limited tool coverage at first.
- **Risks:** a container escape. Mitigated by having no secrets in that container.
