"""The gateway's requests and answers, and the provider-neutral shape of one model turn."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

ANSWER_TOOL = "answer"  # the one tool every prompt offers: its input schema is the task's answer schema


@dataclass(frozen=True)
class Price:
    """US dollars per million tokens (the unit of the AWS Price List)."""

    input_per_mtok: Decimal
    output_per_mtok: Decimal

    def cost_micros(self, tokens_in: int, tokens_out: int) -> int:
        """Millionths of a dollar. A price per million tokens times a token count is already in millionths, so
        the only rounding is to a whole number, half up."""
        exact = Decimal(tokens_in) * self.input_per_mtok + Decimal(tokens_out) * self.output_per_mtok
        return int(exact.to_integral_value(rounding=ROUND_HALF_UP))


@dataclass(frozen=True)
class Route:
    """Which model answers, in which region, at what price. The caller reads these from the control panel; the region
    is the tenant's own, so the data stays there."""

    model: str
    region: str
    price: Price


Pii = Literal["none", "pii", "sensitive_pii"]


@dataclass(frozen=True)
class Samples:
    """Some of one column's values as the file has them, with what its profile says about them (ADR-0053). Only the
    gateway turns them into prompt text, masked (``masking``, D6)."""

    pii: Pii
    semantic: str | None = None  # the profile's semantic type (email, phone, person_name, free_text ...)
    values: tuple[str, ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class Ask:
    org_id: uuid.UUID
    task: str
    inputs: Mapping[str, str]
    route: Route
    dataset_id: uuid.UUID | None = None
    version: int | None = None  # None: the task's latest prompt
    # Cell values, by column, for a prompt with a ``samples`` input; the gateway masks them with ``mask_key``, the
    # tenant's own key (``Vault.derive``). Never put a value in ``inputs``.
    samples: Mapping[str, Samples] | None = field(default=None, repr=False)
    mask_key: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Answer:
    value: Any  # fits the prompt's schema
    prompt_version: str
    model: str
    attempts: int  # 1, or 2 when the repair turn was needed; 0 from the response cache
    tokens_in: int
    tokens_out: int
    cost_micros: int
    cached: bool = False  # the same prompt's earlier answer, for the same organisation and model


Stop = Literal["done", "max_tokens", "refused"]


@dataclass(frozen=True)
class ModelReply:
    """One assistant turn, whatever the provider."""

    tool_input: Any  # the arguments of the answer tool, if the model called it; else None
    text: str  # any text the model wrote
    stop: Stop
    tokens_in: int
    tokens_out: int
    # The provider's own form of this turn, replayed before a repair (e.g. Converse content blocks).
    turn: Any = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class Repair:
    previous: ModelReply
    problems: tuple[str, ...]


@dataclass(frozen=True)
class ModelRequest:
    model: str
    region: str
    system: str
    user: str
    tool_description: str
    schema: Mapping[str, Any]
    max_output_tokens: int
    temperature: float
    repair: Repair | None = None
    tool_name: str = ANSWER_TOOL


def repair_instruction(request: ModelRequest) -> str:
    """What the model is told after an answer that does not fit (one place, so every provider says the same)."""
    if request.repair is None:
        raise ValueError("not a repair request")
    lines = "\n".join(f"- {p}" for p in request.repair.problems)
    return (
        f"That answer does not fit the required schema:\n{lines}\n"
        f"Call the {request.tool_name} tool again with a complete, corrected answer."
    )
