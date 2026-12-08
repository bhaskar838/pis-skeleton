"""The Control DB side of the Model Gateway (plan D3, ADR-0048).

- :meth:`LlmLedger.llm_mode`: the policy the gateway asks before every call. The platform switch
  (``fuel_lines.llm_enabled``) first, then the organisation's active ``llm_processing`` consent (ADR-0038). An
  organisation with no such record has not agreed to LLM processing, so its mode is ``off``.
- :meth:`LlmLedger.record`: the meter. One ``llm_call`` row per call, written in the organisation's scope.
- :meth:`LlmLedger.route`: which model answers for an organisation, where and at what price. The region is the
  organisation's own; the model is the panel's ``fuel_lines.mapping_model``, which must have an in-region route
  there; the prices come from ``fuel_lines.llm_prices``.

control-api never imports the gateway: the transform worker imports control-api, and D4 keeps the gateway out of it.
The mapping worker (P2-T6a) passes an :class:`LlmLedger` to the gateway as its policy and its meter; the shared types
are in ``dcs_contracts.llm``.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Final, cast

from sqlalchemy import select

from control_api.config import ConfigRegistry
from control_api.config.llm_models import MODELS_BY_ID, price_key
from control_api.config.registry import MAPPING_MODEL
from control_api.consent import LLM_PROCESSING
from control_api.db import Database
from control_api.models import ConsentRecord, LlmCallRecord, Org
from dcs_contracts.llm import LLM_MODES, LlmCall, LlmMode

LLM_ENABLED: Final = "fuel_lines.llm_enabled"
LLM_PRICES: Final = "fuel_lines.llm_prices"


class RouteError(LookupError):
    """No usable model for the organisation's region: the panel needs a change (the message says which)."""


@dataclass(frozen=True)
class ModelRoute:
    model: str
    region: str
    input_per_mtok: Decimal  # US$ per million tokens
    output_per_mtok: Decimal


async def mapping_route(config: ConfigRegistry, region: str) -> ModelRoute:
    """The mapping model and its prices in ``region``, from the panel."""
    model = await config.get_str(MAPPING_MODEL)
    known = MODELS_BY_ID.get(model)
    if known is None:
        raise RouteError(f"the mapping model {model!r} is not one DCS can use; choose another in Fuel lines")
    if region not in known.regions:
        raise RouteError(f"{model} has no in-region route in {region}")
    prices = await config.get_rates(LLM_PRICES)
    try:
        price_in = Decimal(prices[price_key(model, region, "in")])
        price_out = Decimal(prices[price_key(model, region, "out")])
    except (KeyError, InvalidOperation):
        raise RouteError(f"fuel_lines.llm_prices has no price for {model} in {region}") from None
    return ModelRoute(model, region, price_in, price_out)


class LlmLedger:
    """The gateway's policy and meter, backed by the Control DB (role ``dcs_control_app``)."""

    def __init__(self, db: Database, config: ConfigRegistry) -> None:
        self._db = db
        self._config = config

    async def llm_mode(self, org_id: uuid.UUID) -> LlmMode:
        if not await self._config.get_bool(LLM_ENABLED):
            return "off"
        async with self._db.org_tx(org_id, None) as s:
            details = await s.scalar(
                select(ConsentRecord.details).where(
                    ConsentRecord.org_id == org_id,
                    ConsentRecord.purpose == LLM_PROCESSING,
                    ConsentRecord.source_id.is_(None),
                    ConsentRecord.revoked_at.is_(None),
                )
            )
        mode = (details or {}).get("mode")
        return cast(LlmMode, mode) if mode in LLM_MODES else "off"

    async def record(self, call: LlmCall) -> None:
        async with self._db.org_tx(call.org_id, None) as s:
            s.add(
                LlmCallRecord(
                    org_id=call.org_id,
                    task=call.task,
                    prompt_version=call.prompt_version,
                    provider=call.provider,
                    model=call.model,
                    region=call.region,
                    attempt=call.attempt,
                    status=call.status,
                    tokens_in=call.tokens_in,
                    tokens_out=call.tokens_out,
                    cost_micros=call.cost_micros,
                    latency_ms=call.latency_ms,
                    dataset_id=call.dataset_id,
                    error=call.error,
                )
            )

    async def route(self, org_id: uuid.UUID) -> ModelRoute:
        """The mapping route for the organisation: always in its own region."""
        async with self._db.org_tx(org_id, None) as s:
            region = await s.scalar(select(Org.region).where(Org.id == org_id))
        if region is None:
            raise RouteError("no such organisation")
        return await mapping_route(self._config, region)
