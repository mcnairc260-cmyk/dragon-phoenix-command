"""Model prices and cost estimates.

Every number here is an ESTIMATE. The bill of the provider is the only confirmed cost.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .canonical import canonical_json

MILLION = Decimal(1_000_000)
PRICES_CHECKED_ON = "2026-12-10"


class Price(BaseModel):
    """US dollars for one million tokens."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input: Decimal = Field(ge=0)
    output: Decimal = Field(ge=0)
    long_prompt_tokens: int | None = Field(default=None, ge=1)
    long_input: Decimal | None = Field(default=None, ge=0)
    long_output: Decimal | None = Field(default=None, ge=0)

    def rates(self, prompt_tokens: int) -> tuple[Decimal, Decimal]:
        if self.long_prompt_tokens is not None and prompt_tokens > self.long_prompt_tokens:
            return (
                self.input if self.long_input is None else self.long_input,
                self.output if self.long_output is None else self.long_output,
            )
        return self.input, self.output


def _p(input_: str, output: str) -> Price:
    return Price(input=Decimal(input_), output=Decimal(output))


# Anthropic list prices, checked on PRICES_CHECKED_ON. Prices can change: an administrator can
# replace them in the settings. Models of other providers need a price from the administrator.
DEFAULT_PRICES: Mapping[str, Price] = {
    "anthropic/claude-fable-5-2": _p("8", "40"),
    "anthropic/claude-opus-5-6": _p("4", "20"),
    "anthropic/claude-opus-5-5": _p("4", "20"),
    "anthropic/claude-opus-5": _p("5", "25"),
    "anthropic/claude-opus-4-8": _p("5", "25"),
    "anthropic/claude-sonnet-5-6": _p("2", "10"),
    "anthropic/claude-sonnet-5-5": _p("2", "10"),
    "anthropic/claude-sonnet-5": _p("2", "10"),
    "anthropic/claude-sonnet-4-6": _p("3", "15"),
    "anthropic/claude-haiku-5-5": Price(
        input=Decimal("0.10"),
        output=Decimal("0.50"),
        long_prompt_tokens=100_000,
        long_input=Decimal("0.50"),
        long_output=Decimal("2.50"),
    ),
    "anthropic/claude-haiku-4-5": _p("1", "5"),
    # The test provider has an invented price, so that spending limits can be tested for free.
    "mock/scripted": _p("100", "500"),
}
FREE_PROVIDERS = frozenset({"ollama"})
"""Local models. They use your electricity, but nobody sends a bill for each token."""


class PriceBook:
    def __init__(self, overrides: Mapping[str, Price] | None = None) -> None:
        self._prices = {**DEFAULT_PRICES, **(overrides or {})}

    def find(self, provider: str, model: str) -> Price | None:
        price = self._prices.get(f"{provider}/{model}")
        if price is None and provider in FREE_PROVIDERS:
            return _p("0", "0")
        return price


def cost(price: Price, input_tokens: int, output_tokens: int) -> Decimal:
    input_rate, output_rate = price.rates(input_tokens)
    return (input_tokens * input_rate + output_tokens * output_rate) / MILLION


def most_input_tokens(params: Mapping[str, Any]) -> int:
    """An upper limit for the prompt size.

    A token holds at least one byte, so the number of bytes can never be too low. It is often
    about four times too high. That is right for a safety limit: AEGIS holds back this amount
    before the call and gives the unused part back after it.
    """
    sent = {k: params.get(k) for k in ("system", "messages", "tools")}
    extra = 1000 + 50 * len(params.get("messages") or []) + 100 * len(params.get("tools") or [])
    return len(canonical_json(sent)) + extra


def worst_case(params: Mapping[str, Any], price: Price) -> tuple[Decimal, int]:
    """The highest possible cost and token count of one model call."""
    input_tokens = most_input_tokens(params)
    output_tokens = int(params["max_output_tokens"])
    return cost(price, input_tokens, output_tokens), input_tokens + output_tokens
