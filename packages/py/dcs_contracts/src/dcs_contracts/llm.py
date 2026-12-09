"""What the Model Gateway and the Control DB share about LLM calls (plan D3, ADR-0048).

The gateway (``dcs_model_gateway``) makes the calls; control-api reads the tenant's ``llm_processing`` mode and
writes one ``llm_call`` row per call. Neither imports the other: control-api is imported by the transform worker,
which may never reach the gateway (D4), so the types they exchange live here.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Final, Literal

# The tenant's choice (ADR-0038), after the platform switch: ``off`` and ``self_hosted_only`` (no self-hosted model
# yet, F2) mean templates and rules only.
LlmMode = Literal["masked", "off", "self_hosted_only"]
LLM_MODES: Final[tuple[LlmMode, ...]] = ("masked", "off", "self_hosted_only")

# ok: a valid answer. invalid: the answer did not fit the task's schema. refused: the model or its provider
# declined (content filter). error: the provider failed (throttling, timeout, access).
LlmCallStatus = Literal["ok", "invalid", "refused", "error"]
LLM_CALL_STATUSES: Final[tuple[LlmCallStatus, ...]] = ("ok", "invalid", "refused", "error")


@dataclass(frozen=True)
class LlmCall:
    """One request to a model: a row of the Control DB's ``llm_call`` (SPEC §11.1). Never any prompt or answer
    text: only what it was for, what it cost and how it ended."""

    org_id: uuid.UUID
    task: str
    prompt_version: str  # "<task>@v<N>"
    provider: str  # bedrock | openai_compatible | fake
    model: str
    region: str  # where the model ran: the tenant's region
    attempt: int  # 1, or 2 for the repair turn
    status: LlmCallStatus
    tokens_in: int
    tokens_out: int
    cost_micros: int  # millionths of a US dollar
    latency_ms: int
    dataset_id: uuid.UUID | None = None  # the tenant dataset the call was about, if any
    error: str | None = None  # an error class or code, never a message from the provider
