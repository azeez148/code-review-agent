"""Unit tests for review_agent.llm.registry: model choice and cost."""

from dataclasses import replace
from decimal import Decimal
from typing import Any

import pytest

from review_agent.llm.client import ModelUsage
from review_agent.llm.registry import (
    _MODELS,
    UnknownModelError,
    cost_usd,
    selectable_model,
    worst_case_usd,
)
from review_agent.settings import Settings


def test_the_default_model_is_selectable() -> None:
    assert selectable_model(Settings.model_fields["ai_review_model"].default).selectable


@pytest.mark.parametrize("name", ["claude-opus-5-5-20260401", "", "claude-opus-4-8"])
def test_unknown_or_price_only_models_are_refused_with_the_choices(name: str) -> None:
    with pytest.raises(UnknownModelError, match="claude-opus-5-5, claude-sonnet-5-5"):
        selectable_model(name)


def test_cost_is_exact() -> None:
    usage = [ModelUsage("claude-opus-5-5", input_tokens=60_000, output_tokens=20_000)]

    assert cost_usd(usage) == Decimal("0.64")


def test_every_kind_of_token_has_its_own_price() -> None:
    million = 1_000_000
    usage = [ModelUsage("claude-sonnet-5-5", million, million, million, million)]

    assert cost_usd(usage) == Decimal("14.60")  # 2 + 10 + 0.10 + 2.50


def test_each_model_that_ran_is_charged_at_its_own_price() -> None:
    usage = [
        ModelUsage("claude-opus-5-5", input_tokens=1_000_000, output_tokens=0),
        ModelUsage("claude-opus-4-8", input_tokens=1_000_000, output_tokens=0),
    ]

    assert cost_usd(usage) == Decimal(9)


def test_a_model_without_a_price_is_charged_at_the_highest_price() -> None:
    usage = [ModelUsage("claude-next", input_tokens=1_000_000, output_tokens=1_000_000)]

    assert cost_usd(usage) == Decimal(30)


def test_no_usage_costs_nothing() -> None:
    assert cost_usd([]) == 0


def test_a_gemini_review_is_counted_at_the_paid_price() -> None:
    spec = selectable_model("gemini-4-hydrogen")
    worst = worst_case_usd(spec.name, input_tokens=62_000, max_output_tokens=20_000)

    assert spec.provider == "gemini"
    assert worst == Decimal("0.243")  # nothing for a second model: Google does not switch


def test_only_anthropic_may_see_private_code() -> None:
    private = {spec.provider for spec in _MODELS if not spec.public_code_only}

    assert private == {"anthropic"}


def test_a_provider_is_not_trusted_with_private_code_by_default() -> None:
    newcomer: Any = "newcomer"
    spec = replace(selectable_model("claude-opus-5-5"), provider=newcomer)

    assert spec.public_code_only


def test_the_worst_case_includes_a_second_model_after_a_refusal() -> None:
    worst = worst_case_usd("claude-opus-5-5", input_tokens=10_000, max_output_tokens=20_000)

    assert worst == Decimal("0.44") + Decimal("0.55")  # Opus 5.5, then Opus 5 or 4.8


def test_every_fallback_has_a_known_price() -> None:
    for spec in _MODELS:
        assert set(spec.fallbacks) <= {s.name for s in _MODELS}


def test_the_default_run_limit_allows_the_largest_review() -> None:
    limit = Settings.model_fields["ai_review_run_limit_usd"].default

    assert worst_case_usd("claude-opus-5-5", input_tokens=62_000, max_output_tokens=20_000) <= limit
