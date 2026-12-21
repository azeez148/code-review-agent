"""The models we know: their provider, limits and prices.

Responsibility:
    Hold model facts as data, so that no other module names a model or a price.

Owns:
    ``ModelSpec``, the list of models, the cost calculation, and which providers may receive
    code from private repositories.

Does not own:
    Which model is used (``Settings.ai_review_model``) or how much may be spent
    (Phase 5a Task 2).

Boundaries:
    Pure data and arithmetic. Money is ``Decimal``: binary floats cannot represent most
    prices exactly, and the error would grow with every sum.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, Literal

from review_agent.llm.client import ModelUsage
from review_agent.log import get_logger

Provider = Literal["anthropic", "gemini"]

# Everyone else gets public code only, so a provider that is added later is never trusted by
# accident. Google uses what it receives in its free tier to improve its products, and an API
# key does not tell us which tier it belongs to (D32).
_MAY_SEE_PRIVATE_CODE: Final[frozenset[Provider]] = frozenset({"anthropic"})

_MILLION: Final = Decimal(1_000_000)

_log = get_logger(__name__)


class UnknownModelError(ValueError):
    """The configured model is not one that reviews may use."""


@dataclass(frozen=True, slots=True)
class ModelSpec:
    """One model. Prices are US dollars per million tokens.

    ``fallbacks`` are the models the provider may switch to after a refusal. Models that only
    appear there are not ``selectable``: we just need their price.
    """

    name: str
    provider: Provider
    input_price: Decimal
    output_price: Decimal
    cache_read_price: Decimal
    cache_write_price: Decimal
    selectable: bool = True
    fallbacks: tuple[str, ...] = ()

    @property
    def public_code_only(self) -> bool:
        """Whether code from private repositories must never be sent to this model."""
        return self.provider not in _MAY_SEE_PRIVATE_CODE


# https://platform.claude.com/docs/en/about-claude/pricing, checked 2026-12-12.
# Cache writes are the 5-minute kind. Anthropic does not publish which fallback it picks; an
# unlisted one is still charged, at the highest price (``cost_usd``).
_MODELS: Final = (
    ModelSpec(
        name="claude-opus-5-5",
        provider="anthropic",
        input_price=Decimal("4"),
        output_price=Decimal("20"),
        cache_read_price=Decimal("0.20"),
        cache_write_price=Decimal("5"),
        fallbacks=("claude-opus-5", "claude-opus-4-8"),
    ),
    ModelSpec(
        name="claude-sonnet-5-5",
        provider="anthropic",
        input_price=Decimal("2"),
        output_price=Decimal("10"),
        cache_read_price=Decimal("0.10"),
        cache_write_price=Decimal("2.50"),
        fallbacks=("claude-sonnet-5",),
    ),
    ModelSpec(
        name="claude-opus-5",
        provider="anthropic",
        input_price=Decimal("5"),
        output_price=Decimal("25"),
        cache_read_price=Decimal("0.50"),
        cache_write_price=Decimal("6.25"),
        selectable=False,
    ),
    ModelSpec(
        name="claude-opus-4-8",
        provider="anthropic",
        input_price=Decimal("5"),
        output_price=Decimal("25"),
        cache_read_price=Decimal("0.50"),
        cache_write_price=Decimal("6.25"),
        selectable=False,
    ),
    ModelSpec(
        name="claude-sonnet-5",
        provider="anthropic",
        input_price=Decimal("2"),
        output_price=Decimal("10"),
        cache_read_price=Decimal("0.20"),
        cache_write_price=Decimal("2.50"),
        selectable=False,
    ),
    # https://ai.google.dev/gemini-api/docs/pricing, checked 2026-12-12. These are the prices
    # of the paid tier; the free tier is counted the same, so that the limits also hold if
    # the key is ever moved to a paid project (D33). Cache writes cost this from 2027-01-12.
    ModelSpec(
        name="gemini-4-hydrogen",
        provider="gemini",
        input_price=Decimal("1.50"),
        output_price=Decimal("7.50"),
        cache_read_price=Decimal("0.075"),
        cache_write_price=Decimal("1.875"),
    ),
)
_BY_NAME: Final = {spec.name: spec for spec in _MODELS}


def selectable_model(name: str) -> ModelSpec:
    """Return the model to review with.

    Raises:
        UnknownModelError: naming the valid choices, so a typo is easy to fix at startup.
    """
    spec = _BY_NAME.get(name)
    if spec is None or not spec.selectable:
        choices = ", ".join(sorted(s.name for s in _MODELS if s.selectable))
        msg = f"unknown review model {name!r}; choose one of: {choices}"
        raise UnknownModelError(msg)
    return spec


def worst_case_usd(model: str, *, input_tokens: int, max_output_tokens: int) -> Decimal:
    """Return the most one call can cost, for reserving money before it is made.

    A model can write almost its whole answer, then refuse and hand over to another model
    that does all the work again. Both are billed.
    """
    spec = selectable_model(model)
    first = cost_usd([ModelUsage(model, input_tokens, max_output_tokens)])
    second = (
        cost_usd([ModelUsage(name, input_tokens, max_output_tokens)]) for name in spec.fallbacks
    )
    return first + max(second, default=Decimal(0))


def cost_usd(usage: Iterable[ModelUsage]) -> Decimal:
    """Return the cost of a call, at the price of each model that ran.

    This is an upper bound: some refusals are free, but still report tokens. A model
    without a known price is charged at the highest price for each kind of token, because a
    cost that looks too low would let spending pass its limit.
    """
    total = Decimal(0)
    for entry in usage:
        spec = _BY_NAME.get(entry.model)
        if spec is None:
            _log.warning("model_price_unknown", model=entry.model, effect="highest price used")
        priced = (spec,) if spec is not None else _MODELS
        total += entry.input_tokens * max(s.input_price for s in priced)
        total += entry.output_tokens * max(s.output_price for s in priced)
        total += entry.cache_read_tokens * max(s.cache_read_price for s in priced)
        total += entry.cache_write_tokens * max(s.cache_write_price for s in priced)
    return total / _MILLION
