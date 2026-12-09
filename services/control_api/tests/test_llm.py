"""The Control DB side of the Model Gateway (P2-T3a, ADR-0048) on a real Control DB: the policy, the meter, the
route, and the panel settings behind them. The last test wires the gateway to the ledger as the mapping worker will."""

from __future__ import annotations

import contextlib
import dataclasses
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select, update

from control_api.audit import Actor
from control_api.config import ConfigRegistry
from control_api.config.catalog import SettingValueError
from control_api.config.llm_models import DEFAULT_PRICES, MODELS_BY_ID, PRICE_KEYS
from control_api.db import Database
from control_api.llm import (
    LLM_BUDGET,
    LLM_CACHE_DAYS,
    LLM_ENABLED,
    LLM_PRICES,
    LlmLedger,
    ModelRoute,
    RouteError,
    mapping_route,
)
from control_api.models import LlmCallRecord, LlmResponseRecord
from dcs_contracts.llm import LlmCall

pytestmark = pytest.mark.integration

MODEL = "fuel_lines.mapping_model"


@pytest.fixture
async def panel(control: Any) -> AsyncIterator[Any]:
    """Set panel values for one test; every one is reset afterwards."""
    touched: list[str] = []
    actor = Actor.system("test")

    async def set_value(key: str, value: Any) -> None:
        touched.append(key)
        await control.state.config.set(key, value, actor=actor)

    yield set_value
    for key in touched:
        await control.state.config.reset(key, actor=actor)


@pytest.fixture
def ledger(control: Any) -> LlmLedger:
    return LlmLedger(control.state.db, control.state.config)


def staff(control: Any) -> dict[str, str]:
    return control.auth(control.tokens.staff("staff_admin-llm", ["staff_admin"], mfa=True))


def call(org_id: uuid.UUID, **over: Any) -> LlmCall:
    base = LlmCall(
        org_id=org_id,
        task="ping",
        prompt_version="ping@v1",
        provider="fake",
        model="zai.glm-5",
        region="ap-south-1",
        attempt=1,
        status="ok",
        tokens_in=6000,
        tokens_out=1000,
        cost_micros=11_040,
        latency_ms=850,
    )
    return dataclasses.replace(base, **over)


async def test_the_mode_follows_the_platform_switch_and_the_consent(
    control: Any, ledger: LlmLedger, panel: Any
) -> None:
    token, org = await control.signup("LLM Mode Traders", "IN", consent=False)
    org_id, headers = uuid.UUID(org["id"]), control.auth(token, org["id"])
    assert await ledger.llm_mode(org_id) == "off"  # no consent yet: no LLM processing

    dpa = (await control.client.get("/v1/consent", headers=headers)).json()["dpa"]["version"]
    for mode in ("masked", "self_hosted_only", "off", "masked"):
        r = await control.client.put(
            "/v1/consent", json={"dpa_version": dpa, "accept_dpa": True, "llm_mode": mode}, headers=headers
        )
        assert r.status_code == 200, r.text
        assert await ledger.llm_mode(org_id) == mode

    await panel(LLM_ENABLED, False)
    control.state.config.invalidate()
    assert await ledger.llm_mode(org_id) == "off"  # the platform switch wins


async def test_each_call_is_one_row_in_its_orgs_scope(control: Any, ledger: LlmLedger) -> None:
    _, a = await control.signup("LLM Meter A", "IN")
    _, b = await control.signup("LLM Meter B", "IN")
    org_a, org_b, dataset = uuid.UUID(a["id"]), uuid.UUID(b["id"]), uuid.uuid4()
    await ledger.record(call(org_a, dataset_id=dataset))
    await ledger.record(
        call(org_a, attempt=2, status="error", tokens_in=0, tokens_out=0, cost_micros=0, error="X")
    )
    await ledger.record(call(org_b))

    async with control.state.db.org_tx(org_a, None) as s:
        rows = (await s.scalars(select(LlmCallRecord).order_by(LlmCallRecord.attempt))).all()
    assert {r.org_id for r in rows} == {org_a}
    first, second = rows
    assert (first.task, first.prompt_version, first.provider, first.model, first.region) == (
        "ping",
        "ping@v1",
        "fake",
        "zai.glm-5",
        "ap-south-1",
    )
    assert (first.status, first.tokens_in, first.tokens_out, first.cost_micros, first.latency_ms) == (
        "ok",
        6000,
        1000,
        11_040,
        850,
    )
    assert (first.dataset_id, first.error, first.ts is not None) == (dataset, None, True)
    assert (second.attempt, second.status, second.error, second.dataset_id) == (2, "error", "X", None)


async def test_the_route_follows_the_org_region_and_the_panel(
    control: Any, ledger: LlmLedger, panel: Any
) -> None:
    _, india = await control.signup("LLM Route India", "IN")
    _, uk = await control.signup("LLM Route UK", "GB")
    assert await ledger.route(uuid.UUID(india["id"])) == ModelRoute(
        "zai.glm-5", "ap-south-1", Decimal("1.2"), Decimal("3.84")
    )
    assert await ledger.route(uuid.UUID(uk["id"])) == ModelRoute(
        "zai.glm-5", "eu-west-2", Decimal("1.55"), Decimal("4.96")
    )

    await panel(MODEL, "deepseek.v3.2")
    await panel(LLM_PRICES, DEFAULT_PRICES | {"deepseek.v3.2/eu-west-2/out": "3.1"})
    control.state.config.invalidate()
    assert await ledger.route(uuid.UUID(uk["id"])) == ModelRoute(
        "deepseek.v3.2", "eu-west-2", Decimal("0.961"), Decimal("3.1")
    )
    with pytest.raises(RouteError, match="no such organisation"):
        await ledger.route(uuid.uuid4())


class StubConfig:
    def __init__(self, model: str, prices: dict[str, str]) -> None:
        self.values = {MODEL: model, LLM_PRICES: prices}

    async def get_str(self, key: str) -> str:
        return str(self.values[key])

    async def get_rates(self, key: str) -> dict[str, str]:
        return dict(self.values[key])  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("model", "prices", "region", "message"),
    [
        ("anthropic.claude-haiku-5-5", DEFAULT_PRICES, "ap-south-1", "not one DCS can use"),
        ("zai.glm-5", DEFAULT_PRICES, "ap-southeast-1", "no in-region route in ap-southeast-1"),
        ("zai.glm-5", {}, "ap-south-1", "no price for zai.glm-5 in ap-south-1"),
        ("zai.glm-5", DEFAULT_PRICES | {"zai.glm-5/ap-south-1/in": "x"}, "ap-south-1", "no price"),
    ],
)
async def test_a_route_that_cannot_be_used(
    model: str, prices: dict[str, str], region: str, message: str
) -> None:
    """Values stored before a catalog change, or a region without a route, stop the call with a clear reason."""
    with pytest.raises(RouteError, match=message):
        await mapping_route(StubConfig(model, prices), region)  # type: ignore[arg-type]


async def test_the_model_must_run_in_every_active_region(
    control: Any, panel: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    for model in MODELS_BY_ID:  # each candidate runs in Mumbai and London, today's active regions
        await panel(MODEL, model)
    only_mumbai = dataclasses.replace(MODELS_BY_ID["deepseek.v3.2"], prices={"ap-south-1": ("0.74", "2.22")})
    monkeypatch.setitem(MODELS_BY_ID, "deepseek.v3.2", only_mumbai)
    with pytest.raises(SettingValueError, match="no in-region route in the active region"):
        await control.state.config.set(MODEL, "deepseek.v3.2", Actor.system("test"))
    r = await control.client.put(
        f"/v1/admin/config/{MODEL}", json={"value": "deepseek.v3.2"}, headers=staff(control)
    )
    assert r.status_code == 422 and "eu-west-2" in r.json()["detail"]


async def test_the_price_table_in_the_panel(control: Any) -> None:
    headers = staff(control)
    body = (await control.client.get("/v1/admin/config", headers=headers)).json()
    settings = {s["key"]: s for sec in body["sections"] for s in sec["settings"]}
    prices = settings[LLM_PRICES]
    assert (prices["type"], prices["choices"], prices["value"]) == ("rates", list(PRICE_KEYS), DEFAULT_PRICES)
    assert prices["value"]["zai.glm-5/ap-south-1/in"] == "1.2"
    model = settings[MODEL]
    assert (model["type"], model["value"], model["choices"]) == ("enum", "zai.glm-5", list(MODELS_BY_ID))
    assert settings[LLM_ENABLED]["value"] is True
    assert "fuel_lines.mapping_effort" not in settings

    changed = DEFAULT_PRICES | {"zai.glm-5/ap-south-1/in": "1.250", "zai.glm-5/ap-south-1/out": 4}
    r = await control.client.put(f"/v1/admin/config/{LLM_PRICES}", json={"value": changed}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["value"]["zai.glm-5/ap-south-1/in"] == "1.25"
    assert r.json()["value"]["zai.glm-5/ap-south-1/out"] == "4"
    missing = {k: v for k, v in DEFAULT_PRICES.items() if k != "zai.glm-5/ap-south-1/in"}
    bad = await control.client.put(f"/v1/admin/config/{LLM_PRICES}", json={"value": missing}, headers=headers)
    assert bad.status_code == 422 and "a number is needed for every entry" in bad.json()["detail"]
    await control.client.delete(f"/v1/admin/config/{LLM_PRICES}", headers=headers)


async def test_the_gateway_meters_through_the_ledger(control: Any, ledger: LlmLedger) -> None:
    """The wiring the mapping worker uses (P2-T6a): the ledger is the gateway's policy and meter, and its route
    becomes the gateway's."""
    from dcs_model_gateway import Ask, ModelGateway, Price, Route
    from dcs_model_gateway.providers import FakeProvider

    _, org = await control.signup("LLM Gateway Wiring", "IN")
    org_id = uuid.UUID(org["id"])
    found = await ledger.route(org_id)
    route = Route(found.model, found.region, Price(found.input_per_mtok, found.output_per_mtok))
    gateway = ModelGateway(FakeProvider.answering({"status": "ok", "echo": "kiwi"}), ledger, ledger)
    answer = await gateway.ask(Ask(org_id, "ping", {"word": "kiwi"}, route))
    assert answer.value == {"status": "ok", "echo": "kiwi"}

    async with control.state.db.org_tx(org_id, None) as s:
        (row,) = (await s.scalars(select(LlmCallRecord))).all()
    assert (row.prompt_version, row.provider, row.model, row.region, row.status) == (
        "ping@v1",
        "fake",
        "zai.glm-5",
        "ap-south-1",
        "ok",
    )
    assert row.cost_micros == answer.cost_micros > 0


@contextlib.asynccontextmanager
async def as_mapping_worker(
    control: Any, cluster: Any
) -> AsyncIterator[tuple[LlmLedger, ConfigRegistry, Database]]:
    """The ledger as the mapping worker has it: its own Control DB role, panel values only."""
    db = Database(cluster.control("dcs_control_mapping"), pool_size=1)
    config = ConfigRegistry(db, control.settings, lambda: None, values_only=True)
    try:
        yield LlmLedger(db, config), config, db
    finally:
        await db.dispose()


async def test_the_budget_is_the_panels_less_this_months_calls(
    control: Any, ledger: LlmLedger, panel: Any
) -> None:
    _, a = await control.signup("LLM Budget A", "IN")
    _, b = await control.signup("LLM Budget B", "IN")
    org_a, org_b = uuid.UUID(a["id"]), uuid.UUID(b["id"])
    assert await ledger.budget_left(org_a) == 25_000_000  # the default: US$25 a month
    await panel(LLM_BUDGET, 1)
    await ledger.record(call(org_a, cost_micros=300_000))
    await ledger.record(call(org_a, cost_micros=200_000))
    last_month = datetime.now(UTC).replace(day=1, hour=0, minute=0) - timedelta(minutes=5)
    async with control.state.db.org_tx(org_a, None) as s:  # before this calendar month: does not count
        s.add(LlmCallRecord(org_id=org_a, task="ping", prompt_version="ping@v1", provider="fake", model="m",
                            region="ap-south-1", attempt=1, status="ok", tokens_in=0, tokens_out=0,
                            cost_micros=900_000, latency_ms=0, ts=last_month))  # fmt: skip
    assert await ledger.budget_left(org_a) == 500_000
    assert await ledger.budget_left(org_b) == 1_000_000
    await ledger.record(call(org_a, cost_micros=600_000))
    assert await ledger.budget_left(org_a) == -100_000  # the last call may overshoot; the next is refused


async def test_the_cache_keeps_answers_per_org_for_the_panels_days(
    control: Any, cluster: Any, panel: Any
) -> None:
    _, a = await control.signup("LLM Cache A", "IN")
    _, b = await control.signup("LLM Cache B", "IN")
    org_a, org_b, key, other = uuid.UUID(a["id"]), uuid.UUID(b["id"]), "ab" * 32, "cd" * 32
    async with as_mapping_worker(control, cluster) as (cache, config, db):
        assert await cache.get(org_a, key) is None
        await cache.put(org_a, key, "ping@v1", "zai.glm-5", {"status": "ok", "echo": "kiwi"})
        assert await cache.get(org_a, key) == {"status": "ok", "echo": "kiwi"}
        assert await cache.get(org_b, key) is None  # an organisation's answers are its own
        await cache.put(org_a, key, "ping@v1", "zai.glm-5", {"status": "ok", "echo": "lime"})
        assert await cache.get(org_a, key) == {"status": "ok", "echo": "lime"}  # replaced

        async with db.org_tx(org_a, None) as s:  # thirty-one days later
            await s.execute(
                update(LlmResponseRecord).values(created_at=datetime.now(UTC) - timedelta(days=31))
            )
        assert await cache.get(org_a, key) is None  # past the panel's 30 days
        await cache.put(org_a, other, "ping@v1", "zai.glm-5", {"status": "ok", "echo": "fig"})
        async with control.state.db.org_tx(org_a, None) as s:  # the expired one went with that write
            assert (await s.scalars(select(LlmResponseRecord.key))).all() == [other]

        await panel(LLM_CACHE_DAYS, 0)
        config.invalidate()
        assert await cache.get(org_a, other) is None  # no cache
        await cache.put(org_a, key, "ping@v1", "zai.glm-5", {"status": "ok", "echo": "kiwi"})
        async with control.state.db.org_tx(org_a, None) as s:
            assert (await s.scalars(select(LlmResponseRecord.key))).all() == [other]


async def test_the_mapping_workers_gateway_asks_once(control: Any, cluster: Any) -> None:
    """The worker's wiring (ADR-0056): the ledger is policy, meter and cache; a repeated prompt costs one call."""
    from dcs_model_gateway import Ask, ModelGateway, Price, Route
    from dcs_model_gateway.providers import FakeProvider

    _, org = await control.signup("LLM Cache Wiring", "IN")
    org_id = uuid.UUID(org["id"])
    async with as_mapping_worker(control, cluster) as (ledger, _, _db):
        found = await ledger.route(org_id)
        route = Route(found.model, found.region, Price(found.input_per_mtok, found.output_per_mtok))
        fake = FakeProvider.answering({"status": "ok", "echo": "kiwi"})
        gateway = ModelGateway(fake, ledger, ledger, cache=ledger)
        first = await gateway.ask(Ask(org_id, "ping", {"word": "kiwi"}, route))
        again = await gateway.ask(Ask(org_id, "ping", {"word": "kiwi"}, route))
    assert (first.cached, again.cached, again.value) == (False, True, first.value)
    assert len(fake.requests) == 1
    async with control.state.db.org_tx(org_id, None) as s:
        assert len((await s.scalars(select(LlmCallRecord))).all()) == 1
