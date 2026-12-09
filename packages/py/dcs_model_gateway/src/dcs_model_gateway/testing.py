"""In-memory stand-ins for the policy, the meter and the response cache, for tests of the gateway and its callers."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from dcs_contracts.llm import LlmCall, LlmMode


@dataclass
class FixedPolicy:
    """Every organisation has ``mode`` and ``budget`` left (millionths of a dollar); remembers who was asked about."""

    mode: LlmMode = "masked"
    asked: list[uuid.UUID] = field(default_factory=list)
    budget: int = 10**12

    async def llm_mode(self, org_id: uuid.UUID) -> LlmMode:
        self.asked.append(org_id)
        return self.mode

    async def budget_left(self, org_id: uuid.UUID) -> int:
        return self.budget


@dataclass
class ListMeter:
    """Keeps every call; raises ``fail`` instead when it is set."""

    calls: list[LlmCall] = field(default_factory=list)
    fail: Exception | None = None

    async def record(self, call: LlmCall) -> None:
        if self.fail is not None:
            raise self.fail
        self.calls.append(call)


@dataclass
class MemoryCache:
    """Answers by (organisation, key), kept for ever; raises ``fail`` on a write when it is set."""

    entries: dict[tuple[uuid.UUID, str], Any] = field(default_factory=dict)
    fail: Exception | None = None

    async def get(self, org_id: uuid.UUID, key: str) -> Any | None:
        return self.entries.get((org_id, key))

    async def put(self, org_id: uuid.UUID, key: str, prompt_version: str, model: str, value: Any) -> None:
        if self.fail is not None:
            raise self.fail
        self.entries[(org_id, key)] = value
