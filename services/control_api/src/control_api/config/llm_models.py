"""The models the mapping may use (F2, ADR-0048), where each runs, and what each costs.

F2: one model on Amazon Bedrock, the same in every region, billed as plain Bedrock usage (no Marketplace
subscription, no use-case form) and running on demand *inside* each region, so a tenant's data stays in its region.
Each entry lists the regions where the model has such a route: its plain model ID, never a cross-region inference
profile. Every model here answered a test call in each listed region on 2026-12-08; none has a route in Singapore.

The prices are the AWS Price List's on-demand standard tier per region, 2026-12-08, in US dollars per million
tokens. They are only the defaults of the panel's price table (``fuel_lines.llm_prices``): staff change that when AWS
changes its prices, without a release.

Adding a model is a code change (a new route has to be checked by a test call first); choosing among these is a panel
change (``fuel_lines.mapping_model``).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal

PriceSide = Literal["in", "out"]
SIDES: Final[tuple[PriceSide, ...]] = ("in", "out")


@dataclass(frozen=True)
class MappingModel:
    id: str  # the Bedrock model ID
    name: str
    prices: Mapping[str, tuple[str, str]]  # region → (input, output) US$ per million tokens

    @property
    def regions(self) -> frozenset[str]:
        return frozenset(self.prices)


MAPPING_MODELS: Final[tuple[MappingModel, ...]] = (
    MappingModel(
        "zai.glm-5",
        "GLM 5",
        {"ap-south-1": ("1.2", "3.84"), "eu-west-2": ("1.55", "4.96"), "us-east-1": ("1", "3.2")},
    ),
    MappingModel(
        "moonshotai.kimi-k2.5",
        "Kimi K2.5",
        {"ap-south-1": ("0.72", "3.6"), "eu-west-2": ("0.93", "4.65"), "us-east-1": ("0.6", "3")},
    ),
    MappingModel(
        "deepseek.v3.2",
        "DeepSeek V3.2",
        {"ap-south-1": ("0.74", "2.22"), "eu-west-2": ("0.961", "2.8675"), "us-east-1": ("0.62", "1.85")},
    ),
    MappingModel(
        "minimax.minimax-m2.5",
        "MiniMax M2.5",
        {"ap-south-1": ("0.36", "1.44"), "eu-west-2": ("0.47", "1.86"), "us-east-1": ("0.3", "1.2")},
    ),
)
MODELS_BY_ID: Final[dict[str, MappingModel]] = {m.id: m for m in MAPPING_MODELS}
DEFAULT_MAPPING_MODEL: Final = "zai.glm-5"


def price_key(model: str, region: str, side: PriceSide) -> str:
    """A cell of the price table: ``<model>/<region>/<in|out>``."""
    return f"{model}/{region}/{side}"


PRICE_KEYS: Final[tuple[str, ...]] = tuple(
    price_key(m.id, region, side) for m in MAPPING_MODELS for region in sorted(m.prices) for side in SIDES
)
DEFAULT_PRICES: Final[dict[str, str]] = {
    price_key(m.id, region, side): m.prices[region][i]
    for m in MAPPING_MODELS
    for region in sorted(m.prices)
    for i, side in enumerate(SIDES)
}
