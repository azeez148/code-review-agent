"""Work out what a run reviews: settings, then scope, then context.

Responsibility:
    Fetch what each of these steps needs from GitHub, and run them in order.

Owns:
    The in-memory workspace of one execution, the per-run limits, and which commit
    each thing is read from.

Does not own:
    The rules: settings (``config``), scope (``scope``) and context (``context``) are
    decided by pure functions. Nor showing the result (``runs.report``).

Boundaries:
    One instance per execution, never shared: it holds a customer's code. Code stays in
    memory; stage summaries, which are stored, contain only counts and fixed words.
"""

from collections import Counter
from dataclasses import dataclass
from typing import Any, Final

from review_agent.config.repository import (
    CONFIG_PATH,
    MAX_CONFIG_BYTES,
    LoadedConfig,
    load_config,
    too_large,
)
from review_agent.context.builder import DropReason, ReviewContext, SourceFile, build_context
from review_agent.github.changes import Comparison
from review_agent.github.client import ContentTooLargeError, GitHubAppClient
from review_agent.runs.target import RunTarget, RunTargets
from review_agent.scope.files import ReviewFile, ReviewScope, select_files

MAX_FILES: Final = 50  # per run (D25)
MAX_FILE_BYTES: Final = 256 * 1024  # per file (D25)


@dataclass(frozen=True, slots=True)
class PreparedReview:
    """Everything decided before a reviewer looks at the code.

    ``scope`` and ``context`` are ``None`` if the repository switched reviews off.
    """

    base_sha: str
    settings: LoadedConfig
    changes_settings: bool
    scope: ReviewScope | None
    context: ReviewContext | None


class Preparation:
    """The workspace of one execution of one run.

    Each step remembers its result and first makes sure the earlier steps have run. So
    when a run resumes after a crash, skipped stages are simply worked out again: the
    commits are fixed, and so is the answer.
    """

    def __init__(self, targets: RunTargets, github: GitHubAppClient) -> None:
        """Nothing is read until the first step runs."""
        self._targets = targets
        self._github = github
        self._target: RunTarget | None = None
        self._settings: LoadedConfig | None = None
        self._comparison: Comparison | None = None
        self._scope: ReviewScope | None = None
        self._context: ReviewContext | None = None

    def resolve_config(self, run_id: int) -> dict[str, Any]:
        """Stage: read the repository's settings from the base commit."""
        settings = self._load_settings(run_id)
        # Not the problem text: it can quote the file, and belongs on the pull request.
        return {"source": settings.source, "enabled": settings.config.enabled}

    def compute_scope(self, run_id: int) -> dict[str, Any]:
        """Stage: decide which files are reviewed."""
        scope = self._load_scope(run_id)
        if scope is None:
            return {"skipped": "disabled"}
        return {
            "files": len(scope.files),
            "changed_lines": sum(len(file.added_lines) for file in scope.files),
            "skipped_files": dict(Counter(file.reason.value for file in scope.skipped)),
            "truncated": scope.truncated,
        }

    def build_context(self, run_id: int) -> dict[str, Any]:
        """Stage: choose the code a reviewer sees."""
        context = self._load_context(run_id)
        if context is None:
            return {"skipped": "disabled"}
        return {
            "files": len(context.files),
            "estimated_tokens": context.tokens,
            "redacted_lines": sum(file.redacted_lines for file in context.files),
            "dropped_files": dict(Counter(file.reason.value for file in context.dropped)),
        }

    def result(self, run_id: int) -> PreparedReview:
        """Return all decisions, working out again whatever a crash lost."""
        context = self._load_context(run_id)
        # Needed even if reviews are off: the pull request may be what turns them on.
        changed = self._load_comparison(run_id).files
        return PreparedReview(
            base_sha=self._load_target(run_id).base_sha,
            settings=self._load_settings(run_id),
            changes_settings=any(
                CONFIG_PATH in (file.path, file.previous_path) for file in changed
            ),
            scope=self._load_scope(run_id),
            context=context,
        )

    def _load_target(self, run_id: int) -> RunTarget:
        if self._target is None:
            self._target = self._targets.load_allowed(run_id)
        if self._target.run_id != run_id:
            msg = "a workspace belongs to one run"
            raise ValueError(msg)
        return self._target

    def _load_settings(self, run_id: int) -> LoadedConfig:
        if self._settings is None:
            target = self._load_target(run_id)
            try:
                # The base commit, never the head: a pull request must not be able to
                # change the rules of its own review (threat T2).
                content = self._github.read_file(
                    target.installation_id,
                    target.repository,
                    CONFIG_PATH,
                    ref=target.base_sha,
                    max_bytes=MAX_CONFIG_BYTES,
                )
            except ContentTooLargeError:
                self._settings = too_large()
            else:
                self._settings = load_config(content)
        return self._settings

    def _load_scope(self, run_id: int) -> ReviewScope | None:
        config = self._load_settings(run_id).config
        if not config.enabled:
            return None
        if self._scope is None:
            self._scope = select_files(
                self._load_comparison(run_id), ignore=config.ignore, max_files=MAX_FILES
            )
        return self._scope

    def _load_comparison(self, run_id: int) -> Comparison:
        if self._comparison is None:
            target = self._load_target(run_id)
            self._comparison = self._github.compare_commits(
                target.installation_id, target.repository, target.base_sha, target.head_sha
            )
        return self._comparison

    def _load_context(self, run_id: int) -> ReviewContext | None:
        scope = self._load_scope(run_id)
        if scope is None:
            return None
        if self._context is None:
            target = self._load_target(run_id)
            self._context = build_context(
                SourceFile(file, self._read(target, file)) for file in scope.files
            )
        return self._context

    def _read(self, target: RunTarget, file: ReviewFile) -> bytes | DropReason:
        try:
            content = self._github.read_blob(
                target.installation_id,
                target.repository,
                file.blob_sha,
                max_bytes=MAX_FILE_BYTES,
            )
        except ContentTooLargeError:
            return DropReason.TOO_LARGE
        # A submodule can have any name; its ID is a commit, so there is no such blob.
        return DropReason.MISSING if content is None else content
