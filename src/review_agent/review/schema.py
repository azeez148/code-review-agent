"""The form in which a model must answer.

Responsibility:
    Define what a finding looks like when it comes back from a model.

Owns:
    The candidate types and the allowed categories, severities and confidence levels.

Does not own:
    Whether a finding is true or may be shown (``review.validation``), or the rest of the
    wording sent to the model (``review.prompt``).

Boundaries:
    Everything in ``CandidateReview`` is sent to the model, including docstrings and field
    descriptions: write them for the model. Limits on numbers and lengths don't belong here.
    The provider does not enforce them, and one value outside a limit would make the whole answer
    invalid; ``review.validation`` rejects only the finding concerned.
"""

from enum import StrEnum

from pydantic import BaseModel, Field


class Category(StrEnum):
    """The kind of problem."""

    BUG = "bug"
    SECURITY = "security"
    CONCURRENCY = "concurrency"
    ERROR_HANDLING = "error_handling"
    PERFORMANCE = "performance"


class Severity(StrEnum):
    """How bad the result of the problem is, worst first."""

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class Confidence(StrEnum):
    """How sure you are that the problem is real, surest first."""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class CandidateFinding(BaseModel):
    """One problem in the changed code."""

    file: int = Field(description="The number of the file, from its header.")
    start_line: int = Field(description="The first line of the problem, as numbered.")
    end_line: int = Field(description="The last line of the problem; often the same line.")
    quote: str = Field(
        description="The code of those lines, copied exactly, without line numbers or markers."
    )
    category: Category
    severity: Severity
    confidence: Confidence
    title: str = Field(description="The problem in one short sentence, without Markdown.")
    explanation: str = Field(
        description="When it goes wrong and what happens then, in two to four sentences."
    )
    recommendation: str = Field(description="How to fix it, in one or two sentences.")


class CandidateReview(BaseModel):
    """The result of the review. An empty list means that no problem was found."""

    findings: list[CandidateFinding]
