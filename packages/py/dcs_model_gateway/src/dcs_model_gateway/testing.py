"""In-memory stand-ins for the policy and the meter, for tests of the gateway and of its callers."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from dcs_contracts.llm import LlmCall, LlmMode


@dataclass
class FixedPolicy:
    """Every organisation has ``mode``; remembers who was asked about."""

    mode: LlmMode = "masked"
    asked: list[uuid.UUID] = field(default_factory=list)

    async def llm_mode(self, org_id: uuid.UUID) -> LlmMode:
        self.asked.append(org_id)
        return self.mode


@dataclass
class ListMeter:
    """Keeps every call; raises ``fail`` instead when it is set."""

    calls: list[LlmCall] = field(default_factory=list)
    fail: Exception | None = None

    async def record(self, call: LlmCall) -> None:
        if self.fail is not None:
            raise self.fail
        self.calls.append(call)
