"""What every provider adapter offers the gateway."""

from __future__ import annotations

from typing import Protocol

from dcs_model_gateway.types import ModelReply, ModelRequest


class Provider(Protocol):
    @property
    def name(self) -> str:
        """``bedrock``, ``fake``, later ``openai_compatible`` (P2-T3b): stored in ``llm_call.provider``."""
        ...

    @property
    def self_hosted(self) -> bool:
        """True only for a model DCS runs itself (none yet, F2): the only kind a ``self_hosted_only`` tenant allows."""
        ...

    async def complete(self, request: ModelRequest) -> ModelReply:
        """One model turn. Raises ``ProviderUnavailableError`` or ``ProviderFailedError``; never repeats a turn
        itself."""
        ...
