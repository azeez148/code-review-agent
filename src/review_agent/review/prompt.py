"""Turn prepared code into a question for a model.

Responsibility:
    Build the request: our instructions, and the code laid out as data.

Owns:
    The instructions (``prompts/review.md``), their version, the markup around each file and
    the size of the answer.

Does not own:
    Which code is shown (``context``), the form of the answer (``review.schema``), or
    whether the call may be made (``review.spending``).

Boundaries:
    Pure functions. Untrusted text goes only into ``material``, never into
    ``instructions``, and cannot imitate our markup: every line of code starts with our
    prefix, and paths are written as JSON strings on one line.
"""

import hashlib
import json
import re
from importlib import resources
from typing import Final

from review_agent.context.builder import ReviewContext
from review_agent.llm.client import Effort, StructuredRequest
from review_agent.review.schema import CandidateReview

# Includes the model's thinking. With the largest context, the worst case must stay below
# the spending limit per run (D28), or large reviews would never start; a test checks it.
MAX_OUTPUT_TOKENS: Final = 20_000

_INSTRUCTIONS: Final = (
    resources.files("review_agent.review").joinpath("prompts", "review.md").read_text("utf-8")
)
_LABEL: Final = "v1"  # change it together with the layout in _material

# Characters other than "\n" that a model may read as the start of a new line. Without a
# prefix of ours, what follows them could pass for markup.
_HIDDEN_LINE_BREAKS: Final = re.compile("[\r\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")


def _version() -> str:
    """Identify the exact wording, so that nobody can change it and forget the version.

    The form of the answer counts too: its descriptions are part of what the model reads.
    """
    schema = json.dumps(CandidateReview.model_json_schema(), sort_keys=True)
    digest = hashlib.sha256(f"{_INSTRUCTIONS}\0{schema}".encode()).hexdigest()
    return f"{_LABEL}-{digest[:12]}"


PROMPT_VERSION: Final = _version()


def build_request(
    context: ReviewContext, *, model: str, effort: Effort
) -> StructuredRequest[CandidateReview]:
    """Ask for a review of all shown files.

    The answer refers to files by number, counted from 1 in the order of ``context.files``.

    Raises:
        ValueError: if no file is shown; that is not worth a paid call.
    """
    if not context.files:
        msg = "there is no code to review"
        raise ValueError(msg)
    return StructuredRequest(
        model=model,
        instructions=_INSTRUCTIONS,
        material=_material(context),
        output_type=CandidateReview,
        max_output_tokens=MAX_OUTPUT_TOKENS,
        effort=effort,
    )


def _material(context: ReviewContext) -> str:
    parts = []
    for number, file in enumerate(context.files, start=1):
        view = "whole file" if file.whole else "excerpts"
        code = _HIDDEN_LINE_BREAKS.sub(" ", file.render())
        # json.dumps writes line ends and invisible characters in a path as \n or \u202e.
        parts.append(
            f"=== File {number}: {json.dumps(file.path)} ({file.language}, {view}) ===\n"
            f"{code}\n"
            f"=== End of file {number} ==="
        )
    return "\n\n".join(parts)
