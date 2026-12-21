"""``normalise_tool@v1`` (P4-T3b, SPEC §5.2, plan D12, ADR-0129 §2): a tool name an owner typed in onboarding that no
catalog entry matches closely, shown to the model with the closest entries.

The model sees the name as typed and the entries' IDs and names: catalog data, never a tenant's records, so there are
no samples to mask (the gateway still scans the rendered prompt for personal data, ADR-0055). Its answer must be one
of the IDs it was shown, or ``none``; anything else is refused, and whatever it says is only a suggestion the owner
confirms. An organisation whose LLM processing is off is never asked, and every call is metered and cached by the
gateway like any other (ADR-0056).
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from typing import Any, Final, Protocol

from control_api.llm import ModelRoute, RouteError
from dcs_contracts.llm import LlmMode
from dcs_contracts.workflows import CatalogChoice, NormaliseInput, NormaliseResult
from dcs_model_gateway import (
    Answer,
    Ask,
    BudgetSpentError,
    InvalidAnswerError,
    LlmNotAllowedError,
    ModelRefusedError,
    Price,
    PromptLeakError,
    ProviderFailedError,
    ProviderUnavailableError,
    Route,
)
from dcs_model_gateway.providers.fake import tool_reply
from dcs_model_gateway.types import ModelReply, ModelRequest

TASK: Final = "normalise_tool"
NONE: Final = "none"
MAX_CANDIDATES: Final = 20
_TYPED = re.compile(r"<typed>(.*)</typed>", re.DOTALL)


class Gateway(Protocol):
    async def ask(self, ask: Ask) -> Answer: ...


class Ledger(Protocol):
    async def llm_mode(self, org_id: uuid.UUID) -> LlmMode: ...

    async def route(self, org_id: uuid.UUID) -> ModelRoute: ...


def inputs(name: str, candidates: Sequence[CatalogChoice]) -> dict[str, str]:
    """The prompt's inputs: the name as typed, and one entry a line, ``<id>: <name>``."""
    return {"name": name, "candidates": "\n".join(f"{c.id}: {c.name}" for c in candidates)}


def chosen(value: Any, candidates: Sequence[CatalogChoice]) -> NormaliseResult:
    """The model's answer, kept only when it is ``none`` or one of the entries it was shown."""
    match = value.get("match") if isinstance(value, dict) else None
    if match == NONE:
        return NormaliseResult("none")
    if isinstance(match, str) and match in {c.id for c in candidates}:
        return NormaliseResult("matched", match)
    return NormaliseResult("failed")


async def suggest(gateway: Gateway, ledger: Ledger, inp: NormaliseInput) -> NormaliseResult:
    """Ask the model, unless it may not be asked. Never raises for the model's sake: the plan goes on without it."""
    org_id = uuid.UUID(inp.org_id)
    candidates = inp.candidates[:MAX_CANDIDATES]
    if not candidates or await ledger.llm_mode(org_id) == "off":
        return NormaliseResult("skipped")
    try:
        route = await ledger.route(org_id)
    except RouteError:
        return NormaliseResult("skipped")
    ask = Ask(
        org_id=org_id,
        task=TASK,
        inputs=inputs(inp.name, candidates),
        route=Route(route.model, route.region, Price(route.input_per_mtok, route.output_per_mtok)),
    )
    try:
        answer = await gateway.ask(ask)
    except (LlmNotAllowedError, PromptLeakError, BudgetSpentError):
        return NormaliseResult("skipped")
    except (ProviderUnavailableError, ModelRefusedError, InvalidAnswerError, ProviderFailedError):
        return NormaliseResult("failed")
    return chosen(answer.value, candidates)


def dev_answer(request: ModelRequest) -> ModelReply:
    """The dev and CI model's answer (the fake provider): the entry whose name is the typed one with case and spaces
    folded, else ``none``. A stand-in, never a judgement: real suggestions come from a real model."""
    typed = _TYPED.search(request.user)
    folded = "".join((typed.group(1) if typed else "").split()).casefold()
    for line in request.user.splitlines():
        entry_id, sep, name = line.partition(": ")
        if sep and folded and "".join(name.split()).casefold() == folded:
            return tool_reply({"match": entry_id.strip()}, request)
    return tool_reply({"match": NONE}, request)
