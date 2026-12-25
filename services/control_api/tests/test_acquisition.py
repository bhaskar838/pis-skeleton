"""The Acquisition Plan (P4-T3a, ADR-0129): an owner's list of tools planned by §5.2's rules against the catalog in
the Control DB, a typed name taken only when it is exact and otherwise suggested, unknown names kept for triage, the
plan replaced by a new list without losing what was connected, and only for members who work with sources. A name
nothing matches closely is shown to the model on the mapping worker (P4-T3b), whose pick among the entries shown is a
suggestion too, never waited for past three seconds and never asked for an organisation whose LLM processing is
off. A tool's database and DCS Bridge are offered where this deployment has the engine's connector or the adapter, and
from the day it has them (P5-T9, ADR-0167)."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.resources
import json
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import asyncpg
import pytest
from sqlalchemy import select, update

from control_api.audit import Actor
from control_api.bootstrap import CONTROL_DB
from control_api.catalog import Entry, canonical, load
from control_api.models import AcquisitionPlanItem, AuditEvent, CatalogCandidate, CatalogEntry, Source
from control_api.testing import seed_connector
from dcs_contracts.workflows import NORMALISE_TOOL_WORKFLOW, NormaliseInput, NormaliseResult

pytestmark = pytest.mark.integration

SHIPPED = "numbats"
SPEC: dict[str, Any] = {
    "connector_spec_version": "1.0",
    "connector": SHIPPED,
    "version": "1.0.0",
    "auth": [{"type": "api_key", "fields": [{"name": "api_key", "title": "API key", "secret": True}]}],
    "config_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    "streams": [
        {
            "name": "payments",
            "title": "Payments",
            "primary_key": ["id"],
            "cursor_field": None,
            "default": True,
        }
    ],
    "rate_limit": {"strategy": "fixed", "default_rps": 2, "scope": "credential"},
}


def entry(id_: str, name: str, *, api: dict[str, Any], **extra: Any) -> Entry:
    channels = {"api": {"coverage": "NONE"} | api} | extra.pop("channels", {})
    doc = {
        "id": id_,
        "display_name": name,
        "vendor_url": f"https://{id_}.example",
        "categories": ["payments"],
        "deployment": "cloud",
        "channels": channels,
        "verified_source": None,
        "verified_at": None,
    } | extra
    return Entry(doc, hashlib.sha256(canonical(doc)).hexdigest())


@asynccontextmanager
async def owner(cluster: Any) -> AsyncIterator[Any]:
    conn = await asyncpg.connect(
        host=cluster.host,
        port=cluster.port,
        user="dcs_control_owner",
        password=cluster.passwords["dcs_control_owner"],
        database=CONTROL_DB,
    )
    try:
        yield conn
    finally:
        await conn.close()


@pytest.fixture
async def org(control: Any) -> dict[str, Any]:
    token, o = await control.signup("Kesari Naturals", "IN")
    return {"token": token, "id": o["id"], "headers": control.auth(token, o["id"])}


@pytest.fixture
def tag() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture
async def catalog(cluster: Any, tag: str) -> dict[str, Entry]:
    """A connector DCS ships whose API misses payouts, and a desktop ledger with an export guide."""
    await seed_connector(cluster, SPEC)
    pay = entry(
        f"np_{tag}",
        f"Numbat Pay {tag}",
        api={"coverage": "PARTIAL", "connector": SHIPPED, "auth": ["api_key"], "gaps": ["payouts"]},
        channels={"file": {"export_guide": "guides/numbat_pay.md"}},
    )
    ledger = entry(
        f"nl_{tag}",
        f"Numbat Ledger {tag}",
        api={},
        deployment="desktop",
        channels={"file": {"export_guide": "guides/numbat_ledger.md"}},
    )
    async with owner(cluster) as conn:
        await load(conn, [pay, ledger], retire_absent=False)
    return {"pay": pay, "ledger": ledger}


@pytest.fixture
async def panel(control: Any) -> AsyncIterator[Any]:
    touched: list[str] = []
    actor = Actor.system("test")

    async def set_value(key: str, value: Any) -> None:
        touched.append(key)
        await control.state.config.set(key, value, actor=actor)

    yield set_value
    for key in touched:
        await control.state.config.reset(key, actor=actor)


async def planned(control: Any, org: dict[str, Any], tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    r = await control.client.post("/v1/acquisition-plan", json={"tools": tools}, headers=org["headers"])
    assert r.status_code == 200, r.text
    return r.json()["items"]  # type: ignore[no-any-return]


async def candidates(control: Any, org: dict[str, Any]) -> dict[str, tuple[str | None, str]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(
                CatalogCandidate.name_key, CatalogCandidate.normalized_guess, CatalogCandidate.status
            ).where(CatalogCandidate.org_id == uuid.UUID(org["id"]))
        )
    return {key: (guess, status) for key, guess, status in rows.tuples()}


async def test_a_mixed_list_is_planned_by_the_rules(
    control: Any, org: dict[str, Any], catalog: dict[str, Entry], tag: str
) -> None:
    pay, ledger = catalog["pay"], catalog["ledger"]
    unknown, shed = uuid.uuid4().hex[:8], uuid.uuid4().hex[:8]
    started = time.monotonic()
    items = await planned(
        control,
        org,
        [
            {"name": f"Numbat Pay {tag}", "catalog_id": pay.id},
            {"name": f"NUMBAT ledger {tag}"},  # its name, exactly
            {"name": f"Numbat Ledgr {tag}"},  # close: suggested, never taken
            {"name": f"Dukaan {unknown}"},
            {"name": f"Shed Books {shed}", "deployment": "desktop"},
        ],
    )
    assert time.monotonic() - started < 5  # SPEC §5.2's budget for the whole plan
    short = [
        (i["catalog_id"], i["match"], i["channel"], i["offered"], i["options"], i["effort"]) for i in items
    ]
    assert short == [
        (pay.id, "picked", "API", "API", [], "MED"),
        (ledger.id, "name", "FILE", "FILE", ["BRIDGE", "CONCIERGE"], "MED"),
        (None, "none", "FILE", "FILE", ["BROWSER", "CONCIERGE"], "HIGH"),
        (None, "none", "FILE", "FILE", ["BROWSER", "CONCIERGE"], "HIGH"),
        (None, "none", "FILE", "FILE", ["BRIDGE", "CONCIERGE"], "HIGH"),
    ]
    api = items[0]
    assert api["coverage"] == "PARTIAL" and api["missing"] == ["payouts"] and api["complement"] == "FILE"
    assert api["connector_id"] == SHIPPED and api["guide_id"] == "guides/numbat_pay.md" and api["built"]
    assert (
        items[1]["display_name"] == f"Numbat Ledger {tag}"
        and items[1]["guide_id"] == "guides/numbat_ledger.md"
    )
    assert items[2]["suggestion"] == {
        "catalog_id": ledger.id,
        "display_name": f"Numbat Ledger {tag}",
        "by": "trigram",
    }
    assert items[3]["suggestion"] is None and items[3]["tool_label"] == f"Dukaan {unknown}"
    assert all(i["status"] == "planned" and i["source_id"] is None for i in items)

    assert await candidates(control, org) == {
        f"numbat ledgr {tag}": (ledger.id, "new"),
        f"dukaan {unknown}": (None, "new"),
        f"shed books {shed}": (None, "new"),
    }
    r = await control.client.get("/v1/acquisition-plan", headers=org["headers"])
    assert r.status_code == 200 and r.json()["items"] == items
    async with control.state.db.platform_tx() as s:
        details = (
            await s.scalars(
                select(AuditEvent.details).where(
                    AuditEvent.org_id == uuid.UUID(org["id"]), AuditEvent.action == "acquisition_plan.updated"
                )
            )
        ).all()
    assert details == [{"tools": 5, "known": 2, "suggested": 1, "api": 1}]  # counts, never names


def database_spec(connector: str) -> dict[str, Any]:
    """Postgres's own spec, as another connector's: a catalog entry finds it by its engine's name."""
    text_ = importlib.resources.files("dcs_connector_postgres").joinpath("spec.json").read_text("utf-8")
    spec: dict[str, Any] = json.loads(text_)
    return spec | {"connector": connector}


async def test_databases_and_the_bridge_are_offered_where_this_deployment_has_them(
    cluster: Any, control: Any, org: dict[str, Any], tag: str
) -> None:
    await seed_connector(cluster, database_spec("postgres"))
    later = f"numbatdb_{tag}"
    seeds = [
        entry(f"nw_{tag}", "Numbat Warehouse", api={}, channels={"database": {"engine": "postgres"}}),
        entry(
            f"ns_{tag}",
            "Numbat Server",
            api={},
            deployment="self_hosted",
            channels={"database": {"engine": "postgres"}},
        ),
        entry(
            f"no_{tag}",
            "Numbat Old Server",
            api={},
            deployment="self_hosted",
            channels={"database": {"engine": "mssql"}},
        ),
        entry(
            f"nt_{tag}",
            "Numbat Books",
            api={},
            deployment="desktop",
            channels={"bridge": {"adapter": "tally"}},
        ),
        entry(f"nl_{tag}", "Numbat Later", api={}, channels={"database": {"engine": later}}),
        entry(  # DCS has no driver of its own for this one, but its owner's computer may (ADR-0180)
            f"nd_{tag}",
            "Numbat Older Server",
            api={},
            deployment="self_hosted",
            channels={"database": {"engine": "informix"}},
        ),
    ]
    async with owner(cluster) as conn:
        await load(conn, seeds, retire_absent=False)
    items = await planned(control, org, [{"name": e.doc["display_name"], "catalog_id": e.id} for e in seeds])
    short = [
        (i["channel"], i["built"], i["offered"], i["available"], i["options"], i["connector_id"], i["effort"])
        for i in items
    ]
    assert short == [
        ("DATABASE", True, "DATABASE", ["DATABASE", "FILE"], ["FILE"], "postgres", "MED"),
        ("BRIDGE", True, "BRIDGE", ["BRIDGE", "DATABASE", "FILE"], ["DATABASE", "FILE"], "postgres", "HIGH"),
        ("BRIDGE", False, "FILE", ["FILE"], ["DATABASE", "FILE"], None, "HIGH"),
        ("BRIDGE", True, "BRIDGE", ["BRIDGE", "FILE"], ["FILE"], None, "HIGH"),
        ("DATABASE", False, "FILE", ["FILE"], ["FILE"], None, "MED"),
        ("BRIDGE", True, "BRIDGE", ["BRIDGE", "FILE"], ["DATABASE", "FILE"], None, "HIGH"),
    ]

    # S-02 says the same of each system: what this deployment can read it with.
    async def catalogued(id_: str) -> tuple[str | None, str | None, str | None]:
        found = (await control.client.get(f"/v1/catalog/{id_}", headers=org["headers"])).json()
        return found["connector"], found["database"], found["bridge"]

    assert [await catalogued(e.id) for e in seeds] == [
        (None, "postgres", "sql"),
        (None, "postgres", "sql"),
        (None, None, None),
        (None, None, "tally"),
        (None, None, None),
        (None, None, "odbc"),
    ]

    # A connector that ships after the plan was made is offered by the same plan, and an entry taken away is not.
    await seed_connector(cluster, database_spec(later))
    async with control.state.db.platform_tx() as s:  # M-04's switch
        await s.execute(update(CatalogEntry).where(CatalogEntry.id == f"nt_{tag}").values(enabled=False))
    after = (await control.client.get("/v1/acquisition-plan", headers=org["headers"])).json()["items"]
    assert (after[4]["built"], after[4]["offered"], after[4]["connector_id"]) == (True, "DATABASE", later)
    assert (after[3]["built"], after[3]["offered"]) == (False, "FILE")
    assert [i["id"] for i in after] == [i["id"] for i in items]


async def test_the_panels_score_decides_what_is_close_enough(
    control: Any, org: dict[str, Any], catalog: dict[str, Entry], tag: str, panel: Any
) -> None:
    await panel("wheels.catalog_match_percent", 95)
    [item] = await planned(control, org, [{"name": f"Numbat Ledgr {tag}"}])
    assert item["suggestion"] is None and item["catalog_id"] is None


async def test_listing_again_keeps_what_was_connected_and_each_name_once(
    control: Any, org: dict[str, Any], catalog: dict[str, Entry], tag: str
) -> None:
    pay = catalog["pay"]
    dukaan, gone, new = (f"{word} {uuid.uuid4().hex[:8]}" for word in ("Dukaan", "Gone", "New"))
    first = await planned(
        control, org, [{"name": "Numbat Pay", "catalog_id": pay.id}, {"name": dukaan}, {"name": gone}]
    )
    async with control.state.db.platform_tx() as s:  # P4-T9b's Connect, and M-04's triage
        await s.execute(
            update(AcquisitionPlanItem)
            .where(AcquisitionPlanItem.id == uuid.UUID(first[0]["id"]))
            .values(status="connected")
        )
        await s.execute(
            update(CatalogCandidate)
            .where(CatalogCandidate.org_id == uuid.UUID(org["id"]))
            .values(status="researching")
        )

    second = await planned(control, org, [{"name": dukaan.upper()}, {"name": new}])
    by_label = {i["tool_label"].lower(): i for i in second}
    assert set(by_label) == {"numbat pay", dukaan.lower(), new.lower()}  # connected stays; gone is gone
    assert by_label["numbat pay"]["status"] == "connected" and by_label["numbat pay"]["id"] == first[0]["id"]
    assert by_label[dukaan.lower()]["id"] == first[1]["id"]  # the same tool, the same row
    assert by_label[dukaan.lower()]["tool_label"] == dukaan.upper()
    found = await candidates(control, org)
    assert found[dukaan.lower()] == (None, "researching")  # once, and triage kept
    assert found[new.lower()] == (None, "new") and len(found) == 3


async def test_a_list_must_name_entries_the_catalog_offers(
    control: Any, org: dict[str, Any], catalog: dict[str, Entry], tag: str
) -> None:
    r = await control.client.post(
        "/v1/acquisition-plan",
        json={"tools": [{"name": "Shop"}, {"name": "Nope", "catalog_id": f"nope_{tag}"}]},
        headers=org["headers"],
    )
    assert r.status_code == 422 and r.json()["errors"] == ["/tools/1/catalog_id: not in the catalog"]
    r = await control.client.post(
        "/v1/acquisition-plan", json={"tools": [{"name": "?!"}]}, headers=org["headers"]
    )
    assert r.status_code == 422 and r.json()["errors"] == ["/tools/0/name: no letters or digits"]
    assert (await control.client.get("/v1/acquisition-plan", headers=org["headers"])).json() == {"items": []}


async def test_the_plan_is_for_members_who_work_with_sources(
    control: Any, org: dict[str, Any], catalog: dict[str, Entry]
) -> None:
    tools = {"tools": [{"name": "Numbat Pay", "catalog_id": catalog["pay"].id}]}
    for role in ("analyst", "viewer"):  # no sources:read (policies.yaml)
        h = await member(control, org, role)
        assert (await control.client.get("/v1/acquisition-plan", headers=h)).status_code == 403
        assert (await control.client.post("/v1/acquisition-plan", json=tools, headers=h)).status_code == 403
    manager = await member(control, org, "data_manager")
    assert (await control.client.post("/v1/acquisition-plan", json=tools, headers=manager)).status_code == 200
    assert (
        len((await control.client.get("/v1/acquisition-plan", headers=org["headers"])).json()["items"]) == 1
    )

    other_token, other = await control.signup("Other Traders", "IN")
    stranger = control.auth(other_token, other["id"])
    assert (await control.client.get("/v1/acquisition-plan", headers=stranger)).json() == {"items": []}
    assert (await control.client.get("/v1/acquisition-plan")).status_code == 401


async def member(control: Any, o: dict[str, Any], role: str) -> dict[str, str]:
    token, email = await control.user(mfa=True)
    r = await control.client.post(
        f"/v1/orgs/{o['id']}/invites",
        json={"email": email, "role": role},
        headers=control.auth(o["token"], o["id"]),
    )
    assert r.status_code == 201, r.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text).group(1)  # type: ignore[union-attr]
    assert (
        await control.client.post(f"/v1/invites/{invite}/accept", headers=control.auth(token))
    ).status_code == 200
    return control.auth(token, o["id"])  # type: ignore[no-any-return]


# ------------------------------------------------------------------------------------- the model's suggestion


async def consent(control: Any, org: dict[str, Any], mode: str) -> None:
    version = (await control.client.get("/v1/consent", headers=org["headers"])).json()["dpa"]["version"]
    r = await control.client.put(
        "/v1/consent",
        json={"dpa_version": version, "accept_dpa": True, "llm_mode": mode},
        headers=org["headers"],
    )
    assert r.status_code == 200, r.text


async def no_match(inp: NormaliseInput) -> NormaliseResult:
    return NormaliseResult("none")


@dataclass
class Model:
    """``NormaliseToolWorkflow`` as control-api waits for it, answering as ``answer`` says."""

    answer: Callable[[NormaliseInput], Awaitable[NormaliseResult]] = no_match
    asked: list[NormaliseInput] = field(default_factory=list)

    async def __call__(self, inp: NormaliseInput) -> NormaliseResult:
        self.asked.append(inp)
        return await self.answer(inp)


@pytest.fixture
async def model(control: Any) -> AsyncIterator[Model]:
    found = Model()
    control.state.workflows.handlers[NORMALISE_TOOL_WORKFLOW] = found
    yield found
    control.state.workflows.handlers.pop(NORMALISE_TOOL_WORKFLOW, None)


async def test_a_name_nothing_matches_closely_is_shown_to_the_model(
    control: Any, org: dict[str, Any], catalog: dict[str, Entry], tag: str, model: Model
) -> None:
    await consent(control, org, "masked")
    far, odd, nothing = (f"{word} {uuid.uuid4().hex[:8]}" for word in ("Zq", "Xv", "Jw"))

    async def answer(inp: NormaliseInput) -> NormaliseResult:
        if inp.name == far:
            return NormaliseResult("matched", inp.candidates[0].id)
        if inp.name == odd:
            return NormaliseResult("matched", f"not_shown_{tag}")  # never an entry it was not shown
        return NormaliseResult("none")

    model.answer = answer
    items = await planned(
        control,
        org,
        [
            {"name": far},
            {"name": odd},
            {"name": nothing},
            {"name": f"Numbat Ledgr {tag}"},  # the trigram's suggestion: the model is not asked
            {"name": "Numbat Pay", "catalog_id": catalog["pay"].id},
        ],
    )
    assert sorted(inp.name for inp in model.asked) == sorted([far, odd, nothing])
    shown = next(inp for inp in model.asked if inp.name == far)
    assert shown.org_id == org["id"] and 1 <= len(shown.candidates) <= 20
    pick = shown.candidates[0]
    assert items[0]["catalog_id"] is None and items[0]["channel"] == "FILE"  # a suggestion is never taken
    assert items[0]["suggestion"] == {"catalog_id": pick.id, "display_name": pick.name, "by": "model"}
    assert items[1]["suggestion"] is None and items[2]["suggestion"] is None
    assert items[3]["suggestion"]["by"] == "trigram"
    found = await candidates(control, org)
    assert found[far.lower()] == (pick.id, "new") and found[odd.lower()] == (None, "new")


async def test_the_model_is_asked_only_where_it_may_be(
    control: Any, org: dict[str, Any], catalog: dict[str, Entry], model: Model, panel: Any
) -> None:
    far = f"Zq {uuid.uuid4().hex[:8]}"
    # no choice made yet: LLM processing is off (the harness's own signup accepts the DPA, which means masked)
    token, undecided = await control.signup("Undecided Co", "IN", consent=False)
    await planned(control, {"headers": control.auth(token, undecided["id"])}, [{"name": far}])
    await consent(control, org, "off")
    await planned(control, org, [{"name": far}])
    await consent(control, org, "masked")
    await panel("fuel_lines.tool_normalisation", False)
    await planned(control, org, [{"name": far}])
    assert model.asked == []
    await panel("fuel_lines.llm_enabled", False)
    await panel("fuel_lines.tool_normalisation", True)
    await planned(control, org, [{"name": far}])
    assert model.asked == []


async def test_a_slow_or_absent_model_leaves_the_plan_on_time(
    control: Any, org: dict[str, Any], catalog: dict[str, Entry], model: Model
) -> None:
    await consent(control, org, "masked")

    async def slow(inp: NormaliseInput) -> NormaliseResult:
        await asyncio.sleep(30)
        return NormaliseResult("matched", inp.candidates[0].id)

    model.answer = slow
    started = time.monotonic()
    names = [{"name": f"Zq {uuid.uuid4().hex[:8]}"} for _ in range(5)]
    items = await planned(control, org, names)
    assert time.monotonic() - started < 5 and len(model.asked) == 5  # asked at once, not one after another
    assert all(i["suggestion"] is None for i in items)

    control.state.workflows.handlers.pop(NORMALISE_TOOL_WORKFLOW)  # the mapping worker out of reach
    items = await planned(control, org, names[:1])
    assert items[0]["suggestion"] is None


async def test_a_request_for_a_system_the_catalog_lacks_is_kept_once_for_triage(
    control: Any, org: dict[str, Any]
) -> None:
    """ADR-0144: S-02's "Request a connector" keeps the name as a candidate, once per organisation, audited without
    it; a name with no letters or digits is refused, and a viewer may not ask."""
    for name in ("Dukaan", " dukaan "):
        r = await control.client.post("/v1/catalog/requests", json={"name": name}, headers=org["headers"])
        assert r.status_code == 202, r.text
    assert await candidates(control, org) == {"dukaan": (None, "new")}
    r = await control.client.post("/v1/catalog/requests", json={"name": "!!!"}, headers=org["headers"])
    assert r.status_code == 422
    viewer = await member(control, org, "viewer")
    r = await control.client.post("/v1/catalog/requests", json={"name": "Shop till"}, headers=viewer)
    assert r.status_code == 403
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(AuditEvent.details).where(
                AuditEvent.org_id == uuid.UUID(org["id"]), AuditEvent.action == "catalog.connector_requested"
            )
        )
    assert [d for (d,) in rows.tuples()] == [{}, {}]


async def a_source(control: Any, o: dict[str, Any], name: str) -> uuid.UUID:
    source_id = uuid.uuid4()
    async with control.state.db.platform_tx() as s:
        s.add(Source(id=source_id, org_id=uuid.UUID(o["id"]), channel="upload", name=name, config={}))
    return source_id


async def test_the_checklist_skips_puts_back_and_links_the_organisations_own_source(
    control: Any, org: dict[str, Any], catalog: dict[str, Entry], tag: str
) -> None:
    """ADR-0145: O-03's checklist. A tool skipped and put back; done with a source of the organisation's, which then
    stays through a new plan that leaves the tool out; another organisation's source, a source on a tool not done,
    another organisation's item and a viewer are refused; audited without names."""
    items = await planned(
        control,
        org,
        [{"name": f"Numbat Pay {tag}", "catalog_id": catalog["pay"].id}, {"name": f"Dukaan {tag}"}],
    )
    pay, dukaan = items[0]["id"], items[1]["id"]

    async def patch(item: str, body: dict[str, Any], headers: dict[str, str] | None = None) -> Any:
        return await control.client.patch(
            f"/v1/acquisition-plan/{item}", json=body, headers=headers or org["headers"]
        )

    r = await patch(dukaan, {"status": "skipped"})
    assert r.status_code == 200, r.text
    assert [(i["status"], i["source_id"]) for i in r.json()["items"]] == [
        ("planned", None),
        ("skipped", None),
    ]
    r = await patch(dukaan, {"status": "planned"})
    assert r.json()["items"][1]["status"] == "planned"

    mine = await a_source(control, org, "Numbat Pay")
    r = await patch(pay, {"status": "connected", "source_id": str(mine)})
    assert r.status_code == 200, r.text
    assert (r.json()["items"][0]["status"], r.json()["items"][0]["source_id"]) == ("connected", str(mine))
    left = await planned(control, org, [{"name": f"Dukaan {tag}"}])
    assert sorted((i["tool_label"], i["status"]) for i in left) == [
        (f"Dukaan {tag}", "planned"),
        (f"Numbat Pay {tag}", "connected"),
    ]

    token, other = await control.signup("Other Traders", "IN")
    theirs = await a_source(control, {"id": other["id"]}, "Theirs")
    r = await patch(dukaan, {"status": "connected", "source_id": str(theirs)})
    assert r.status_code == 422
    r = await patch(dukaan, {"status": "skipped", "source_id": str(mine)})
    assert r.status_code == 422
    r = await patch(dukaan, {"status": "skipped"}, control.auth(token, other["id"]))
    assert r.status_code == 404
    r = await patch(str(uuid.uuid4()), {"status": "skipped"})
    assert r.status_code == 404
    viewer = await member(control, org, "viewer")
    assert (await patch(dukaan, {"status": "skipped"}, viewer)).status_code == 403

    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(AuditEvent.details)
            .where(
                AuditEvent.org_id == uuid.UUID(org["id"]),
                AuditEvent.action == "acquisition_plan.item_updated",
            )
            .order_by(AuditEvent.id)
        )
    assert [d for (d,) in rows.tuples()] == [
        {"status": "skipped", "source": False},
        {"status": "planned", "source": False},
        {"status": "connected", "source": True},
    ]


async def test_a_request_leaves_the_guess_the_plan_made(
    control: Any, org: dict[str, Any], catalog: dict[str, Entry], tag: str
) -> None:
    """A name the plan kept with a suggestion, then requested on S-02: one candidate, the plan's guess kept."""
    await planned(control, org, [{"name": f"Numbat Ledgr {tag}"}])
    r = await control.client.post(
        "/v1/catalog/requests", json={"name": f"numbat  ledgr {tag}"}, headers=org["headers"]
    )
    assert r.status_code == 202, r.text
    assert await candidates(control, org) == {f"numbat ledgr {tag}": (catalog["ledger"].id, "new")}
