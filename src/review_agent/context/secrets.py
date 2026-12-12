"""Replace secrets in source code before it is shown to a model (threat T6).

Responsibility:
    Find secret-shaped text in lines of code and replace it.

Owns:
    The patterns for secrets in code; free-text ones are shared with ``log``.

Does not own:
    Deciding what code is shown, or checking model output (Phase 5).

Boundaries:
    Works line by line and never adds or removes a line, so line numbers stay true.
    It prefers replacing too much: a hidden harmless value costs little, a leaked key a
    lot. Patterns avoid nested repetition, so long lines are scanned in linear time.
"""

import re
from collections.abc import Sequence
from typing import Final

from review_agent.log import REDACTED, redact_text

_KEY_START: Final = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_KEY_END: Final = re.compile(r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")

_CODE_SECRETS: Final = (
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),  # AWS access key IDs
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),  # Slack
    re.compile(r"\b[rs]k_(?:live|test)_[A-Za-z0-9]{16,}"),  # Stripe
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),  # JWT
)
# A quoted value given to a name that suggests a secret: password = "...", "apiKey": "..."
_ASSIGNED: Final = re.compile(
    r"""(?i)((?:password|passwd|pwd|secret|token|api_?key|access_?key|private_?key|auth)"""
    r"""[A-Za-z0-9_]{0,40}["']?\s{0,5}(?::|=|:=)\s{0,5}[bfru]{0,2}["'])[^"'\s]{8,}(["'])"""
)


def redact_lines(lines: Sequence[str]) -> tuple[tuple[str, ...], int]:
    """Return the lines with secrets replaced, and how many lines changed.

    The lines must be consecutive, from the start of a file or a removed block, because
    a private key spans lines: every line from its first to its last is replaced.
    """
    result: list[str] = []
    changed = 0
    in_key = False
    for line in lines:
        if in_key or _KEY_START.search(line):
            in_key = not _KEY_END.search(line)
            new = REDACTED
        else:
            new = redact_text(line)
            for pattern in _CODE_SECRETS:
                new = pattern.sub(REDACTED, new)
            new = _ASSIGNED.sub(rf"\g<1>{REDACTED}\g<2>", new)
        changed += new != line
        result.append(new)
    return tuple(result), changed
