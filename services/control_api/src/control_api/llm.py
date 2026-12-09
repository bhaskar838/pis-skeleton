"""The Control DB side of the Model Gateway (plan D3, ADR-0048).

- :meth:`LlmLedger.llm_mode`: the policy the gateway asks before every call. The platform switch
  (``fuel_lines.llm_enabled``) first, then the organisation's active ``llm_processing`` consent (ADR-0038). An
  organisation with no such record has not agreed to LLM processing, so its mode is ``off``.
- :meth:`LlmLedger.record`: the meter. One ``llm_call`` row per call, written in the organisation's scope.
- :meth:`LlmLedger.route`: which model answers for an organisation, where and at what price. The region is the
  organisation's own; the model is the panel's ``fuel_lines.mapping_model``, which must have an in-region route
  there; the prices come from ``fuel_lines.llm_prices``.
- :meth:`LlmLedger.budget_left`: the policy's budget (ADR-0056). The panel's ``fuel_lines.llm_monthly_budget_usd``
  less what the organisation's metered calls cost this calendar month (UTC).
- :meth:`LlmLedger.get` and :meth:`LlmLedger.put`: the response cache (``llm_response``), answers kept for
  ``fuel_lines.llm_cache_days`` (0: no cache).

control-api never imports the gateway: the transform worker imports control-api, and D4 keeps the gateway out of it.
The mapping worker (P2-T6a) passes an :class:`LlmLedger` to the gateway as its policy and its meter; the shared types
are in ``dcs_contracts.llm``.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Final, cast

from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert

from control_api.config import ConfigRegistry
from control_api.config.llm_models import MODELS_BY_ID, price_key
from control_api.config.registry import MAPPING_MODEL
from control_api.consent import LLM_PROCESSING
from control_api.db import Database
from control_api.models import ConsentRecord, LlmCallRecord, LlmResponseRecord, Org
from dcs_contracts.llm import LLM_MODES, LlmCall, LlmMode

LLM_ENABLED: Final = "fuel_lines.llm_enabled"
LLM_PRICES: Final = "fuel_lines.llm_prices"
LLM_BUDGET: Final = "fuel_lines.llm_monthly_budget_usd"
LLM_CACHE_DAYS: Final = "fuel_lines.llm_cache_days"
MONTH_START = "date_trunc('month', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"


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
    """The gateway's policy, meter and response cache, backed by the Control DB (the mapping worker's role,
    ``dcs_control_mapping``; control-api's own for reports and tests)."""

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

    async def budget_left(self, org_id: uuid.UUID) -> int:
        """Millionths of a US dollar the organisation may still spend on models this calendar month (UTC)."""
        budget = await self._config.get_int(LLM_BUDGET) * 1_000_000
        async with self._db.org_tx(org_id, None) as s:
            spent = await s.scalar(
                select(func.coalesce(func.sum(LlmCallRecord.cost_micros), 0)).where(
                    LlmCallRecord.org_id == org_id, LlmCallRecord.ts >= text(MONTH_START)
                )
            )
        return budget - int(spent or 0)

    async def get(self, org_id: uuid.UUID, key: str) -> Any | None:
        """The organisation's cached answer for ``key``, if it is younger than the panel's lifetime."""
        days = await self._config.get_int(LLM_CACHE_DAYS)
        if days <= 0:
            return None
        async with self._db.org_tx(org_id, None) as s:
            return await s.scalar(
                select(LlmResponseRecord.answer).where(
                    LlmResponseRecord.org_id == org_id,
                    LlmResponseRecord.key == key,
                    LlmResponseRecord.created_at > func.now() - timedelta(days=days),
                )
            )

    async def put(self, org_id: uuid.UUID, key: str, prompt_version: str, model: str, value: Any) -> None:
        """Keep an answer (replacing an older one for the same key); the organisation's expired answers go."""
        days = await self._config.get_int(LLM_CACHE_DAYS)
        if days <= 0:
            return
        row = {"prompt_version": prompt_version, "model": model, "answer": value}
        async with self._db.org_tx(org_id, None) as s:
            await s.execute(
                delete(LlmResponseRecord).where(
                    LlmResponseRecord.org_id == org_id,
                    LlmResponseRecord.created_at <= func.now() - timedelta(days=days),
                )
            )
            await s.execute(
                insert(LlmResponseRecord)
                .values(org_id=org_id, key=key, **row)
                .on_conflict_do_update(
                    index_elements=["org_id", "key"], set_={**row, "created_at": func.now()}
                )
            )

    async def route(self, org_id: uuid.UUID) -> ModelRoute:
        """The mapping route for the organisation: always in its own region."""
        async with self._db.org_tx(org_id, None) as s:
            region = await s.scalar(select(Org.region).where(Org.id == org_id))
        if region is None:
            raise RouteError("no such organisation")
        return await mapping_route(self._config, region)
