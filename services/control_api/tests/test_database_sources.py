"""Database sources (P5-T2a, ADR-0154) on a real Control DB: connecting one, letting DCS look into it, choosing its
tables, changing it, syncing it by hand and by schedule, and who may do and see what; and the same of one that a paired
machine reads (P5-T5b2, ADR-0178). The acquire worker is a stand-in that keeps a discovery sealed as the worker does
(``acquire_worker/tests/test_databases.py`` and ``test_table_syncs.py`` run the real one). No response, log line or
audit detail holds the password, and no audit detail a table's name."""

from __future__ import annotations

import base64
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as upsert
from temporalio.testing import ActivityEnvironment

from control_api import source_schedules as ss
from control_api.audit import Actor
from control_api.certificates_testing import Issued, authority, issue
from control_api.config.catalog import egress_addresses_key
from control_api.db import Database
from control_api.deps import OrgContext
from control_api.mailer import MemoryMailer
from control_api.models import (
    AuditEvent,
    Credential,
    Notification,
    Source,
    SourceDiscovery,
    SyncRun,
    TenantKey,
)
from control_api.realtime import MemoryPublisher
from control_api.sftp import parse_public_key
from control_api.testing import TRANSIT_PRIVATE, FakeSchedules, seed_agent, seed_connector
from control_api.workflows.inputs import (
    ScheduledSync,
    ScheduledSyncInput,
    SourceSchedulesInput,
    sync_schedule_id,
)
from dcs_connector_sdk.sql.catalog import to_bytes
from dcs_connector_sdk.sql.discovery import Discovery
from dcs_connector_sdk.sql.odbc import SPEC as ODBC
from dcs_connector_sdk.types import ColumnInfo, StreamDescriptor
from dcs_contracts.connector_spec import CREDENTIAL_HOSTS
from dcs_contracts.workflows import (
    ACQUIRE_TASK_QUEUE,
    CHECK_SOURCE_WORKFLOW,
    DISCOVER_SOURCE_WORKFLOW,
    HOLD_MINUTES,
    MAKE_KEY_PAIR_WORKFLOW,
    SERVER_CERTIFICATE_PURPOSE,
    SERVER_CERTIFICATE_WORKFLOW,
    SOURCE_AUTH_KIND,
    SOURCE_DISCOVERY_PURPOSE,
    SSH_KEY_KIND,
    STORE_CREDENTIAL_WORKFLOW,
    SYNC_SOURCE_WORKFLOW,
    CheckSourceInput,
    CheckSourceResult,
    DiscoverSourceInput,
    DiscoverSourceResult,
    MakeKeyPairInput,
    MakeKeyPairResult,
    ServerCertificateInput,
    ServerCertificateResult,
    StoreCredentialInput,
    StoreCredentialResult,
    SyncSourceInput,
    server_certificate_record,
    sync_workflow_id,
)
from dcs_vault import TenantKey as VaultTenantKey
from dcs_vault import build_aad
from dcs_vault.transit import TransitBox, load_private, open_box

pytestmark = pytest.mark.integration

PASSWORD = "pw-ReadOnly-90210"
SPEC: dict[str, Any] = {
    "connector_spec_version": "2.0",
    "connector": "stonebase",
    "version": "1.0.0",
    "auth": [
        {
            "type": "basic",
            "fields": [
                {"name": "user", "title": "User", "secret": False, "max_length": 63},
                {"name": "password", "title": "Password", "secret": True, "max_length": 200},
            ],
        }
    ],
    "config_schema": {
        "type": "object",
        "properties": {
            "host": {"type": "string", "title": "Host", "format": "hostname", "maxLength": 253},
            "database": {"type": "string", "title": "Database", "maxLength": 63},
        },
        "required": ["host", "database"],
        "additionalProperties": False,
    },
    "hosts": ["host"],
    "streams": [],
    "rate_limit": {"strategy": "fixed", "default_rps": 10},
    "database": {
        "engine": "postgres",
        "namespace": "schema",
        "default_namespaces": ["public"],
        "transport": "tls",
        "networks": ["direct"],
        "snippet": {"language": "sql", "text": "CREATE ROLE {{user}} LOGIN PASSWORD '{{password}}';"},
    },
}
WAREHOUSE: dict[str, Any] = {  # asked over its vendor's HTTPS address (ADR-0173)
    **SPEC,
    "connector": "coldlake",
    "version": "1.0.0",
    "config_schema": {
        "type": "object",
        "properties": {"project": {"type": "string", "title": "Project", "maxLength": 63}},
        "required": ["project"],
        "additionalProperties": False,
    },
    "hosts": [],
    "database": {
        "engine": "bigquery",
        "namespace": "dataset",
        "transport": "https",
        "networks": ["direct"],
        "snippet": {"language": "shell", "text": "gcloud projects list"},
    },
}
KEYED: dict[str, Any] = {  # DCS makes the key it signs in with (ADR-0174)
    **WAREHOUSE,
    "connector": "icehouse",
    "auth": [{"type": "generated_key_pair", "algorithm": "rsa_2048", "help": "Run the snippet."}],
    "database": WAREHOUSE["database"] | {"engine": "snowflake"},
}
INNER: dict[str, Any] = {  # also behind an SSH server of its owner's (ADR-0175)
    **SPEC,
    "connector": "deepbase",
    "config_schema": SPEC["config_schema"]
    | {
        "properties": SPEC["config_schema"]["properties"]
        | {"port": {"type": "integer", "title": "Port", "minimum": 1, "maximum": 65535, "default": 5432}}
    },
    "database": SPEC["database"] | {"networks": ["direct", "ssh"]},
}
# A machine names an engine as the contract does, so this stand-in has a real one's name: only what every version of
# its connector shares is looked at below.
NEARBY: dict[str, Any] = {**SPEC, "connector": "postgres", "version": "0.0.1"}
API: dict[str, Any] = {
    "connector_spec_version": "1.0",
    "connector": "pebbly",
    "version": "1.0.0",
    "auth": [{"type": "api_key", "fields": [{"name": "api_key", "title": "API key", "secret": True}]}],
    "config_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    "streams": [
        {"name": "sales", "title": "Sales", "primary_key": ["id"], "cursor_field": None, "default": True}
    ],
    "rate_limit": {"strategy": "fixed", "default_rps": 2, "scope": "credential"},
}


def found_table(name: str, key: tuple[str, ...], *columns: ColumnInfo, **over: Any) -> StreamDescriptor:
    cursors = tuple(c.name for c in columns if c.cursor == "datetime")
    values: dict[str, Any] = {
        "name": name,
        "title": f"public.{name}",
        "primary_key": key,
        "cursor_field": None,
        "supports_incremental": bool(key and cursors),
        "estimated_rows": 1200,
        "namespace": "public",
        "table": name,
        "kind": "table",
        "columns": columns,
        "cursor_candidates": cursors,
    }
    return StreamDescriptor(**(values | over))


ID = ColumnInfo("id", "BIGINT", False, "integer")
MOVED = ColumnInfo("updated_at", "TIMESTAMP WITH TIME ZONE", True, "datetime")
HOLDS = Discovery(
    (
        found_table("salary_slips", ("id",), ID, MOVED, ColumnInfo("employee", "TEXT", False)),
        found_table("day_book", (), ColumnInfo("day", "DATE", True, "datetime"), ID, estimated_rows=None),
        found_table("dues_view", (), ID, kind="view", estimated_rows=None),
    ),
    left_out=2,
)


@dataclass
class Worker:
    """Stands in for the acquire worker: keeps the credential as a row, and what the database ``holds`` sealed as
    ``acquire.discover_source`` keeps it."""

    control: Any
    db: Database  # the acquire worker's own login: only it writes what was found
    holds: Discovery | str = field(default_factory=lambda: HOLDS)  # or the reason it cannot be read
    slow: bool = False  # the look outlasts the request
    fields: list[dict[str, Any]] = field(default_factory=list)
    hosts: list[str | None] = field(default_factory=list)  # those each credential came sealed for
    looks: list[DiscoverSourceInput] = field(default_factory=list)
    pairs: list[MakeKeyPairInput] = field(default_factory=list)

    async def make_pair(self, inp: MakeKeyPairInput) -> MakeKeyPairResult:
        self.pairs.append(inp)
        aad = build_aad(inp.tenant_id, inp.kind, inp.source_id)
        held = (Credential.source_id == uuid.UUID(inp.source_id)) & (Credential.kind == inp.kind)
        stmt = upsert(Credential).values(
            org_id=uuid.UUID(inp.org_id),
            source_id=uuid.UUID(inp.source_id),
            kind=inp.kind,
            ciphertext=b"sealed",
            nonce=b"n" * 12,
            aad=aad,
        )
        async with self.control.state.db.platform_tx() as s:
            rotated = await s.scalar(select(Credential.id).where(held))
            at = await s.scalar(
                stmt.on_conflict_do_update(
                    index_elements=[Credential.source_id, Credential.kind],
                    index_where=Credential.source_id.isnot(None),
                    set_={"rotated_at": datetime.now(UTC)},
                ).returning(func.coalesce(Credential.rotated_at, Credential.created_at))
            )
        return MakeKeyPairResult(f"PUBLIC{len(self.pairs)}", at.isoformat(), rotated is not None)

    async def store(self, inp: StoreCredentialInput) -> StoreCredentialResult:
        aad = build_aad(inp.tenant_id, inp.kind, inp.source_id)
        fields = json.loads(open_box(load_private(TRANSIT_PRIVATE), TransitBox.from_text(inp.box), aad))
        self.hosts.append(fields.pop(CREDENTIAL_HOSTS, None))
        self.fields.append(fields)
        async with self.control.state.db.platform_tx() as s:
            held = await s.scalar(
                select(Credential.id).where(
                    Credential.source_id == uuid.UUID(inp.source_id), Credential.kind == inp.kind
                )
            )
            if held is None:
                s.add(
                    Credential(
                        org_id=uuid.UUID(inp.org_id),
                        source_id=uuid.UUID(inp.source_id),
                        kind=inp.kind,
                        ciphertext=b"sealed",
                        nonce=b"n" * 12,
                        aad=aad,
                    )
                )
        return StoreCredentialResult(True, rotated=held is not None, fields=len(self.fields[-1]))

    async def look(self, inp: DiscoverSourceInput) -> DiscoverSourceResult | None:
        self.looks.append(inp)
        if self.slow:
            return None
        return await self.keep(inp)

    async def keep(self, inp: DiscoverSourceInput, looked: datetime | None = None) -> DiscoverSourceResult:
        org_id, at = uuid.UUID(inp.org_id), looked or datetime.now(UTC)
        values: dict[str, Any] = {"looked_at": at}
        if isinstance(self.holds, str):
            values |= {"reason": self.holds}
            result = DiscoverSourceResult(False, self.holds)
        else:
            data, held = to_bytes(self.holds)
            async with self.control.state.db.platform_tx() as s:
                key = (await s.execute(select(TenantKey).where(TenantKey.org_id == org_id))).scalar_one()
            aad = build_aad(inp.tenant_id, SOURCE_DISCOVERY_PURPOSE, inp.source_id)
            tkey = VaultTenantKey(inp.tenant_id, key.kms_key_arn, bytes(key.wrapped_dek))
            sealed = await self.control.state.vault.seal(tkey, data, aad)
            values |= {
                "reason": None,
                "found_at": at,
                "tables": len(held.tables),
                "left_out": held.left_out,
                "ciphertext": sealed.ciphertext,
                "nonce": sealed.nonce,
                "aad": sealed.aad,
            }
            result = DiscoverSourceResult(True, None, len(held.tables), held.left_out)
        stmt = upsert(SourceDiscovery).values(source_id=uuid.UUID(inp.source_id), org_id=org_id, **values)
        async with self.db.org_tx(org_id, None) as s:
            await s.execute(
                stmt.on_conflict_do_update(
                    index_elements=[SourceDiscovery.source_id], set_={k: stmt.excluded[k] for k in values}
                )
            )
        return result


@pytest.fixture
async def worker(control: Any, cluster: Any) -> AsyncIterator[Worker]:
    await seed_connector(cluster, SPEC)
    await seed_connector(cluster, API)
    await seed_connector(cluster, WAREHOUSE)
    await seed_connector(cluster, KEYED)
    await seed_connector(cluster, INNER)
    db = Database(cluster.control("dcs_control_acquire"), pool_size=1)
    w = Worker(control, db)
    handlers = {
        STORE_CREDENTIAL_WORKFLOW: w.store,
        DISCOVER_SOURCE_WORKFLOW: w.look,
        MAKE_KEY_PAIR_WORKFLOW: w.make_pair,
    }
    control.state.workflows.handlers |= handlers
    yield w
    for name in handlers:
        control.state.workflows.handlers.pop(name, None)
    await db.dispose()


@pytest.fixture
async def org(control: Any) -> dict[str, Any]:
    token, o = await control.signup(f"Stone Traders {uuid.uuid4().hex[:6]}", "IN")
    return {"token": token, "id": o["id"], "tenant": o["tenant_id"], "headers": control.auth(token, o["id"])}


def body(**over: Any) -> dict[str, Any]:
    return {
        "channel": "database",
        "connector": "stonebase",
        "name": "Shop floor",
        "auth_type": "basic",
        "settings": {"host": "db.shop.example", "database": "shop"},
        "credentials": {"user": "dcs_reader", "password": PASSWORD},
    } | over


async def connected(control: Any, org: dict[str, Any], **over: Any) -> dict[str, Any]:
    r = await control.client.post("/v1/sources", json=body(**over), headers=org["headers"])
    assert r.status_code == 201, r.text
    return r.json()  # type: ignore[no-any-return]


async def looked(control: Any, org: dict[str, Any], src: dict[str, Any]) -> dict[str, Any]:
    r = await control.client.post(f"/v1/sources/{src['id']}/discover", headers=org["headers"])
    assert r.status_code == 200, r.text
    return r.json()  # type: ignore[no-any-return]


async def patch(control: Any, org: dict[str, Any], src: dict[str, Any], change: dict[str, Any]) -> Any:
    return await control.client.patch(f"/v1/sources/{src['id']}", json=change, headers=org["headers"])


async def member(control: Any, o: dict[str, Any], role: str) -> dict[str, str]:
    token, email = await control.user(mfa=True)
    r = await control.client.post(
        f"/v1/orgs/{o['id']}/invites", json={"email": email, "role": role}, headers=o["headers"]
    )
    assert r.status_code == 201, r.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text).group(1)  # type: ignore[union-attr]
    assert (
        await control.client.post(f"/v1/invites/{invite}/accept", headers=control.auth(token))
    ).status_code == 200
    return control.auth(token, o["id"])  # type: ignore[no-any-return]


async def audit_of(control: Any, org_id: str) -> list[tuple[str, dict[str, Any]]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(AuditEvent.action, AuditEvent.details)
            .where(AuditEvent.org_id == uuid.UUID(org_id), AuditEvent.action.like("source.%"))
            .order_by(AuditEvent.id)
        )
    return [(a, d or {}) for a, d in rows.tuples()]


async def stored(control: Any, src: dict[str, Any]) -> Source:
    async with control.state.db.platform_tx() as s:
        source: Source | None = await s.get(Source, uuid.UUID(src["id"]))
        assert source is not None
        return source


async def row_of(control: Any, src: dict[str, Any]) -> SourceDiscovery | None:
    async with control.state.db.platform_tx() as s:
        row: SourceDiscovery | None = await s.get(SourceDiscovery, uuid.UUID(src["id"]))
        return row


# ------------------------------------------------------------------------------------- connecting to syncing
async def test_a_database_is_connected_looked_into_and_its_tables_synced(
    control: Any, org: dict[str, Any], worker: Worker, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    src = await connected(control, org)
    assert (src["channel"], src["status"], src["api"]) == ("database", "active", None)
    assert src["database"] == {
        "connector": "stonebase",
        "auth_type": "basic",
        "settings": {"host": "db.shop.example", "database": "shop"},
        "tables": [],
        "tls": {"mode": "public", "check_name": True, "certificates": []},
        "ssh": None,
        "credential": True,
        "credential_updated_at": src["database"]["credential_updated_at"],
        "public_key": None,  # only a source whose key DCS made has one (ADR-0174)
    }
    assert src["schedule"]["every_minutes"] == src["schedule"]["default_minutes"] == 360
    assert worker.fields == [{"user": "dcs_reader", "password": PASSWORD}]
    url = f"/v1/sources/{src['id']}"

    # nothing is read before the owner chose: no list yet, no sync
    before = (await control.client.get(f"{url}/tables", headers=org["headers"])).json()
    assert before == {"tables": [], "left_out": 0, "found_at": None, "looked_at": None, "reason": None}
    r = await control.client.post(f"{url}/sync", headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("/no-tables")
    r = await patch(control, org, src, {"tables": [{"stream": "salary_slips"}]})
    assert r.status_code == 409 and r.json()["type"].endswith("/tables-not-found-yet")

    out = await looked(control, org, src)
    assert (out["connector"], out["version"], out["streams"], out["looking"]) == (
        "stonebase",
        "1.0.0",
        [],
        False,
    )
    assert worker.looks == [DiscoverSourceInput(org["id"], org["tenant"], src["id"])]
    [(_, _, wf_id, queue)] = [x for x in control.state.workflows.started if x[0] == DISCOVER_SOURCE_WORKFLOW
                              and src["id"] in x[2]]  # fmt: skip
    assert (wf_id, queue) == (f"wf:discover:{org['tenant']}:{src['id']}", ACQUIRE_TASK_QUEUE)
    held = out["tables"]
    assert held["left_out"] == 2 and held["found_at"] == held["looked_at"] and held["reason"] is None
    assert [(t["stream"], t["kind"], t["key"], t["cursors"], t["estimated_rows"], t["column_count"])
            for t in held["tables"]] == [
        ("salary_slips", "table", ["id"], ["updated_at"], 1200, 3),
        ("day_book", "table", [], ["day"], None, 2),
        ("dues_view", "view", [], [], None, 1),
    ]  # fmt: skip
    assert all(t["choice"] is None for t in held["tables"])

    chosen = [
        {"stream": "salary_slips", "cursor": "updated_at", "key": []},
        {"stream": "day_book", "cursor": "day", "key": ["day", "id"]},
    ]
    r = await patch(control, org, src, {"tables": chosen})
    assert r.status_code == 200 and r.json()["database"]["tables"] == chosen, r.text
    held = (await control.client.get(f"{url}/tables", headers=org["headers"])).json()
    assert [t["choice"] for t in held["tables"]] == [*chosen, None]
    one = (await control.client.get(f"{url}/tables/salary_slips", headers=org["headers"])).json()
    assert one["choice"] == chosen[0] and one["columns"] == [
        {"name": "id", "type": "BIGINT", "nullable": False, "cursor": True},
        {"name": "updated_at", "type": "TIMESTAMP WITH TIME ZONE", "nullable": True, "cursor": True},
        {"name": "employee", "type": "TEXT", "nullable": False, "cursor": False},
    ]

    r = await control.client.post(f"{url}/sync", json={"full_refresh": ["other"]}, headers=org["headers"])
    assert r.status_code == 422 and r.json()["errors"] == ["/full_refresh/0: not one of the source's tables"]
    r = await control.client.post(f"{url}/sync", json={"full_refresh": ["day_book"]}, headers=org["headers"])
    assert r.status_code == 202, r.text
    wf = sync_workflow_id(org["tenant"], src["id"])
    [(_, arg, _, queue)] = [
        x for x in control.state.workflows.started if x[0] == SYNC_SOURCE_WORKFLOW and x[2] == wf
    ]
    assert queue == ACQUIRE_TASK_QUEUE
    assert arg == SyncSourceInput(org["id"], org["tenant"], src["id"], r.json()["id"], ["day_book"])

    events = await audit_of(control, org["id"])
    assert events == [
        (
            "source.created",
            {
                "channel": "database",
                "connector": "stonebase",
                "version": "1.0.0",
                "auth_type": "basic",
                "tables": 0,
            },
        ),
        ("source.credential_stored", {"kind": "source_auth", "fields": 2, "rotated": False}),
        ("source.discovered", {"ok": True, "reason": None, "tables": 3, "left_out": 2}),
        ("source.updated", {"tables": 2}),
        ("source.sync_requested", {"sync_run_id": r.json()["id"], "full_refresh": 1}),
    ]
    written = caplog.text + " ".join(str(rec.__dict__) for rec in caplog.records)
    assert PASSWORD not in written and "salary_slips" not in json.dumps(events)
    # the one place a log may hold a table's name is the path of the request the owner's browser made
    assert "employee" not in written
    row = await row_of(control, src)
    assert row is not None and row.ciphertext is not None and b"salary_slips" not in row.ciphertext


@pytest.mark.parametrize(
    ("over", "errors"),
    [
        ({"connector": "pebbly"}, ["/connector: not a database's connector"]),
        ({"connector": "nobody"}, ["/connector: not a connector this release ships"]),
        ({"settings": {"host": "db.shop.example"}}, ["/settings: required"]),
        ({"auth_type": "api_key"}, ["/auth_type: not one of the connector's auths"]),
        ({"credentials": {"user": "dcs_reader"}}, ["/credentials/password: required"]),
        (
            {"channel": "api", "settings": {}},
            ["/connector: a database's connector, which only a database source uses"],
        ),
    ],
)
async def test_databases_that_do_not_fit_the_spec_are_refused(
    control: Any, org: dict[str, Any], worker: Worker, over: dict[str, Any], errors: list[str]
) -> None:
    r = await control.client.post("/v1/sources", json=body(**over), headers=org["headers"])
    assert r.status_code == 422 and r.json()["errors"] == errors, r.text
    assert PASSWORD not in r.text and worker.fields == []
    r = await control.client.post("/v1/sources", json=body(tables=[]), headers=org["headers"])
    assert r.status_code == 422  # tables are chosen once DCS has looked, never at connecting


async def test_a_databases_sign_in_is_tried_as_an_apis_is(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    src = await connected(control, org)
    asked: list[CheckSourceInput] = []

    async def refuses(inp: CheckSourceInput) -> CheckSourceResult:
        asked.append(inp)
        return CheckSourceResult(False, "tls_failed")

    control.state.workflows.handlers[CHECK_SOURCE_WORKFLOW] = refuses
    try:
        r = await control.client.post(f"/v1/sources/{src['id']}/check", headers=org["headers"])
    finally:
        control.state.workflows.handlers.pop(CHECK_SOURCE_WORKFLOW)
    assert r.json() == {"ok": False, "reason": "tls_failed"}
    assert asked == [CheckSourceInput(org["id"], org["tenant"], src["id"])]


# ------------------------------------------------------------------------------------- looking
async def test_a_look_that_fails_keeps_the_list_before_and_says_why(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    src = await connected(control, org)
    first = (await looked(control, org, src))["tables"]
    worker.holds = "unreachable"
    out = (await looked(control, org, src))["tables"]
    assert out["reason"] == "unreachable" and out["tables"] == first["tables"]
    assert out["found_at"] == first["found_at"] and out["looked_at"] > first["looked_at"]
    assert (await audit_of(control, org["id"]))[-1] == (
        "source.discovered",
        {"ok": False, "reason": "unreachable", "tables": 0, "left_out": 0},
    )
    other = await connected(control, org, name="Second")  # one that was never read at all
    out = (await looked(control, org, other))["tables"]
    assert (out["reason"], out["found_at"], out["tables"]) == ("unreachable", None, [])


async def test_a_look_that_outlasts_the_request_goes_on(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    src = await connected(control, org)
    worker.slow = True
    out = await looked(control, org, src)
    assert out["looking"] is True and out["tables"]["looked_at"] is None
    assert (await audit_of(control, org["id"]))[-1] == ("source.discovered", {"looking": True})
    await worker.keep(worker.looks[0])  # the worker finishes; the page asks again
    held = (await control.client.get(f"/v1/sources/{src['id']}/tables", headers=org["headers"])).json()
    assert held["looked_at"] is not None and len(held["tables"]) == 3

    control.state.workflows.handlers.pop(DISCOVER_SOURCE_WORKFLOW)  # no worker answers
    r = await control.client.post(f"/v1/sources/{src['id']}/discover", headers=org["headers"])
    assert r.status_code == 503 and r.json()["type"].endswith("/discover-unavailable")


# ------------------------------------------------------------------------------------- changing
async def test_a_choice_that_does_not_fit_changes_nothing(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    src = await connected(control, org)
    await looked(control, org, src)
    r = await patch(
        control,
        org,
        src,
        {
            "tables": [
                {"stream": "salary_slips", "cursor": "employee"},
                {"stream": "payroll"},
                {"stream": "day_book", "cursor": "day"},
            ],
            "credentials": {"user": "dcs_reader", "password": "another"},
        },
    )
    assert r.status_code == 422 and r.json()["errors"] == [
        "/tables/0/cursor: not a column changes can be read by",
        "/tables/1/stream: not a table DCS found in the database",
        "/tables/2/cursor: changes are read only from a table with a key",
    ]
    r = await patch(control, org, src, {"tables": [{"stream": "day_book"}, {"stream": "day_book"}]})
    assert r.status_code == 422 and r.json()["errors"] == ["/tables: a table named twice"]
    r = await patch(control, org, src, {"streams": ["salary_slips"]})
    assert r.status_code == 422 and r.json()["errors"] == ["/streams: only an API source has streams"]
    assert (await stored(control, src)).config["tables"] == [] and len(worker.fields) == 1


async def test_a_table_out_of_reach_does_not_stop_another_from_being_added(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    src = await connected(control, org)
    await looked(control, org, src)
    slips = {"stream": "salary_slips", "cursor": "updated_at", "key": []}
    assert (await patch(control, org, src, {"tables": [slips]})).status_code == 200
    worker.holds = Discovery(HOLDS.tables[1:])  # the user may no longer read salary_slips
    await looked(control, org, src)
    added = [slips, {"stream": "day_book", "cursor": None, "key": []}]
    r = await patch(control, org, src, {"tables": added})
    assert r.status_code == 200 and r.json()["database"]["tables"] == added, r.text
    assert (await patch(control, org, src, {"tables": [{"stream": "salary_slips"}]})).status_code == 422
    r = await patch(control, org, src, {"tables": []})  # and every one can go
    assert r.status_code == 200 and r.json()["database"]["tables"] == []


async def test_changed_settings_forget_what_was_found_and_wait_for_a_sync(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    """Another host or database name may be another database: its tables are found again, and the next sync reads each
    one whole (the worker leaves states older than ``settings_at``)."""
    src = await connected(control, org)
    await looked(control, org, src)
    chosen = [{"stream": "salary_slips", "cursor": "updated_at", "key": []}]
    await patch(control, org, src, {"tables": chosen})
    moved = {"settings": {"host": "db.shop.example", "database": "shop_2027"}}

    same = await patch(control, org, src, {"settings": src["database"]["settings"]})
    assert same.status_code == 200 and "settings_at" not in (await stored(control, src)).config
    r = await patch(control, org, src, moved | {"tables": chosen})
    assert r.status_code == 422 and r.json()["errors"] == [
        "/tables: choose them after the settings have changed"
    ]

    run = await control.client.post(f"/v1/sources/{src['id']}/sync", headers=org["headers"])
    r = await patch(control, org, src, moved)
    assert r.status_code == 409 and r.json()["type"].endswith("/sync-running")
    assert r.json()["run_id"] == run.json()["id"]
    assert (await patch(control, org, src, {"name": "Shop"})).status_code == 200  # nothing a sync reads
    async with control.state.db.platform_tx() as s:
        await s.execute(
            update(SyncRun).where(SyncRun.source_id == uuid.UUID(src["id"])).values(status="succeeded")
        )

    began = datetime.now(UTC)
    r = await patch(control, org, src, moved)
    assert r.status_code == 200 and r.json()["database"]["tables"] == chosen, r.text
    assert "settings_at" not in r.text
    config = (await stored(control, src)).config
    assert config["settings"] == moved["settings"]
    assert began <= datetime.fromisoformat(config["settings_at"]) <= datetime.now(UTC)
    assert await row_of(control, src) is None
    # a look that began before the change and ends after it is of the database before
    await worker.keep(worker.looks[0], looked=began - timedelta(seconds=5))
    held = (await control.client.get(f"/v1/sources/{src['id']}/tables", headers=org["headers"])).json()
    assert held["tables"] == [] and held["looked_at"] is None
    holds, worker.holds = worker.holds, "unreachable"  # nor does a look that fails now bring it back
    out = (await looked(control, org, src))["tables"]
    assert (out["reason"], out["found_at"], out["tables"]) == ("unreachable", None, [])
    r = await patch(control, org, src, {"tables": [{"stream": "day_book"}]})
    assert r.status_code == 409 and r.json()["type"].endswith("/tables-not-found-yet")
    worker.holds = holds
    assert len((await looked(control, org, src))["tables"]["tables"]) == 3


async def test_a_stored_credential_is_on_record_whatever_the_rest_of_the_change_meets(
    control: Any, org: dict[str, Any], worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = await connected(control, org)
    run_id = uuid.uuid4()

    async def store(inp: StoreCredentialInput) -> StoreCredentialResult:
        result = await worker.store(inp)
        async with control.state.db.platform_tx() as s:  # a scheduled sync begins meanwhile
            await s.execute(
                insert(SyncRun).values(
                    id=run_id,
                    org_id=uuid.UUID(org["id"]),
                    source_id=uuid.UUID(src["id"]),
                    trigger="schedule",
                    status="running",
                )
            )
        return result

    monkeypatch.setitem(control.state.workflows.handlers, STORE_CREDENTIAL_WORKFLOW, store)
    r = await patch(
        control,
        org,
        src,
        {
            "settings": {"host": "db2.shop.example", "database": "shop"},
            "credentials": {"user": "dcs_reader", "password": "another"},
        },
    )
    assert r.status_code == 409 and r.json()["run_id"] == str(run_id)
    assert (await stored(control, src)).config["settings"]["host"] == "db.shop.example"
    assert (await audit_of(control, org["id"]))[-1] == (
        "source.credential_stored",
        {"kind": "source_auth", "fields": 2, "rotated": True},
    )


# ------------------------------------------------------------------------------------- schedules
async def test_a_database_syncs_on_its_own_schedule(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    src = await connected(control, org)
    fake, publisher = FakeSchedules(), MemoryPublisher()
    acts = ss.SourceScheduleActivities(
        control.state.db, control.state.config, publisher, MemoryMailer(), client=lambda: fake
    )
    env = ActivityEnvironment()
    assert await env.run(acts.sync, SourceSchedulesInput(org["id"], org["tenant"])) == 1
    held = fake.schedules[sync_schedule_id(org["tenant"], src["id"])]
    assert held.spec.intervals[0].every == timedelta(hours=6)  # type: ignore[attr-defined]

    firing = ScheduledSyncInput(org["id"], org["tenant"], src["id"])
    assert await env.run(acts.scheduled_sync, firing) == ScheduledSync(reason="no_tables")
    await looked(control, org, src)
    await patch(control, org, src, {"tables": [{"stream": "salary_slips"}]})
    made = await env.run(acts.scheduled_sync, firing)
    assert made.sync_run_id is not None
    async with control.state.db.platform_tx() as s:
        assert await ss.syncs_under_way(s, uuid.UUID(org["id"])) == 1  # under the same cap as an API's
        await s.execute(
            update(Source)
            .where(Source.id == uuid.UUID(src["id"]))
            .values(last_sync_at=datetime.now(UTC) - timedelta(hours=13))
        )
    await env.run(acts.freshness)
    async with control.state.db.platform_tx() as s:
        told = (
            await s.scalars(
                select(Notification.payload).where(
                    Notification.org_id == uuid.UUID(org["id"]), Notification.type == ss.STALE_EVENT
                )
            )
        ).all()
    assert [p["source_id"] for p in told] == [src["id"]] and "12 hours" in told[0]["message"]

    r = await patch(control, org, src, {"status": "paused"})
    assert r.status_code == 200
    await env.run(acts.sync, SourceSchedulesInput(org["id"], org["tenant"]))
    assert fake.schedules[sync_schedule_id(org["tenant"], src["id"])].state.paused is True  # type: ignore[attr-defined]


async def test_a_warehouse_is_asked_daily_and_nobody_pins_its_certificate(
    control: Any, org: dict[str, Any], worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ss, "WAREHOUSES", ("coldlake",))
    lake = {"connector": "coldlake", "settings": {"project": "acme-analytics"}}
    ca = authority("Stone Traders CA")
    trusting = {"tls": {"mode": "ca", "certificate": ca.pem}}
    why = ["/tls: a warehouse shows its vendor's certificate, which the public CAs sign"]
    r = await control.client.post("/v1/sources", json=body(**lake, **trusting), headers=org["headers"])
    assert r.status_code == 422 and r.json()["errors"] == why, r.text
    src = await connected(control, org, **lake, tls={"mode": "public"})
    assert src["schedule"]["every_minutes"] == src["schedule"]["default_minutes"] == 1440
    r = await patch(control, org, src, trusting)
    assert r.status_code == 422 and r.json()["errors"] == why, r.text
    r = await control.client.post(f"/v1/sources/{src['id']}/certificate", headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("vendors-certificate"), r.text

    fake = FakeSchedules()
    acts = ss.SourceScheduleActivities(
        control.state.db, control.state.config, MemoryPublisher(), MemoryMailer(), client=lambda: fake
    )
    await ActivityEnvironment().run(acts.sync, SourceSchedulesInput(org["id"], org["tenant"]))
    held = fake.schedules[sync_schedule_id(org["tenant"], src["id"])]
    assert held.spec.intervals[0].every == timedelta(days=1)  # type: ignore[attr-defined]


# ------------------------------------------------------------------------------------- what its server is trusted by
async def test_a_server_is_trusted_by_its_owners_ca_or_its_own_certificate(
    control: Any, org: dict[str, Any], worker: Worker, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    ca, server = authority("Stone Traders CA"), issue("stone-01")
    src = await connected(control, org, tls={"mode": "ca", "certificate": f"a note\n{ca.pem}"})
    tls = src["database"]["tls"]
    assert (tls["mode"], tls["check_name"]) == ("ca", True)
    assert [(c["subject"], c["sha256"]) for c in tls["certificates"]] == [("Stone Traders CA", ca.sha256)]
    assert (await stored(control, src)).config["tls"] == {
        "mode": "ca",
        "certificate": ca.pem,  # what was read, without the note
        "check_name": True,
    }
    r = await patch(control, org, src, {"tls": {"mode": "pinned", "certificate": server.pem}})
    assert r.status_code == 200 and r.json()["database"]["tls"]["mode"] == "pinned", r.text
    assert (await stored(control, src)).config["tls"] == {"mode": "pinned", "certificate": server.pem}
    same = await patch(control, org, src, {"tls": {"mode": "pinned", "certificate": server.pem}})
    assert same.status_code == 200
    for sent, problem in (
        ({"mode": "pinned", "certificate": server.key_pem}, "private key"),
        ({"mode": "ca", "certificate": ca.server("db").pem}, "not a CA's certificate"),
    ):
        r = await patch(control, org, src, {"tls": sent})
        assert r.status_code == 422 and problem in r.json()["errors"][0], r.text
        assert r.json()["errors"][0].startswith("/tls/certificate: ")
    r = await patch(control, org, src, {"tls": {"mode": "public"}})
    assert r.json()["database"]["tls"] == {"mode": "public", "check_name": True, "certificates": []}
    config = (await stored(control, src)).config
    assert "tls" not in config and "settings_at" not in config  # the same database, whatever it is trusted by
    assert [
        d for a, d in await audit_of(control, org["id"]) if a in ("source.created", "source.updated")
    ] == [
        {
            "channel": "database",
            "connector": "stonebase",
            "version": "1.0.0",
            "auth_type": "basic",
            "tls": "ca",
            "tables": 0,
        },
        {"tls": "pinned"},
        {"tls": "public"},
    ]
    assert "PRIVATE KEY" not in caplog.text


async def test_the_password_is_typed_again_for_another_host(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    """Whoever may change a source may not have the password sent to a server of their own (ADR-0166)."""
    src = await connected(control, org)
    elsewhere = {"settings": {"host": "db.elsewhere.example", "database": "shop"}}
    r = await patch(control, org, src, elsewhere)
    assert r.status_code == 422 and r.json()["errors"] == [
        "/settings/host: type the credential again too: DCS would send it to another host"
    ]
    assert (await stored(control, src)).config["settings"]["host"] == "db.shop.example"
    r = await patch(
        control, org, src, elsewhere | {"credentials": {"user": "dcs_reader", "password": "pw-another-0001"}}
    )
    assert r.status_code == 200 and r.json()["database"]["settings"] == elsewhere["settings"], r.text
    assert worker.fields[-1]["password"] == "pw-another-0001"
    assert worker.hosts == ['{"host": "db.shop.example"}', '{"host": "db.elsewhere.example"}']
    # typed again alone, it is for the host the source has
    r = await patch(control, org, src, {"credentials": {"user": "dcs_reader", "password": "pw-another-0002"}})
    assert r.status_code == 200 and worker.hosts[-1] == worker.hosts[-2]


async def sealed_answer(
    control: Any, inp: ServerCertificateInput, data: bytes, pins_any: bool = False
) -> ServerCertificateResult:
    """What a server showed, sealed as the acquire worker answers it."""
    async with control.state.db.platform_tx() as s:
        key = (
            await s.execute(select(TenantKey).where(TenantKey.org_id == uuid.UUID(inp.org_id)))
        ).scalar_one()
    record = server_certificate_record(inp.source_id, inp.request_id)
    aad = build_aad(inp.tenant_id, SERVER_CERTIFICATE_PURPOSE, record)
    tkey = VaultTenantKey(inp.tenant_id, key.kms_key_arn, bytes(key.wrapped_dek))
    sealed = await control.state.vault.seal(tkey, data, aad)
    text = [base64.b64encode(v).decode() for v in (sealed.ciphertext, sealed.nonce)]
    return ServerCertificateResult(True, None, *text, pins_any)


async def test_the_certificate_a_server_shows_is_compared_before_it_is_pinned(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    src = await connected(control, org)
    url, seen = f"/v1/sources/{src['id']}/certificate", list[ServerCertificateInput]()
    ca, alone = authority(), issue("stone-01", "db.shop.example")
    shows: list[tuple[Issued | str, bool]] = [
        (alone, False),
        (ca.server("db.shop.example"), False),
        (ca.server("db.shop.example"), True),
        (issue("stone-01", days=-1), True),
        ("unreachable", False),
    ]

    async def show(inp: ServerCertificateInput) -> ServerCertificateResult:
        seen.append(inp)
        issued, pins_any = shows[len(seen) - 1]
        if isinstance(issued, str):
            return ServerCertificateResult(False, issued)
        return await sealed_answer(control, inp, issued.der, pins_any)

    control.state.workflows.handlers[SERVER_CERTIFICATE_WORKFLOW] = show
    try:
        out = (await control.client.post(url, headers=org["headers"])).json()
        assert (out["ok"], out["can_pin"], out["pem"]) == (True, True, alone.pem)
        assert (out["certificate"]["sha256"], out["certificate"]["names"]) == (
            alone.sha256,
            ["db.shop.example"],
        )
        pinned = await patch(control, org, src, {"tls": {"mode": "pinned", "certificate": out["pem"]}})
        assert pinned.json()["database"]["tls"]["certificates"] == [out["certificate"]]
        # one another CA signed is pinned only where the engine's driver can; an expired one never
        rest = [(await control.client.post(url, headers=org["headers"])).json() for _ in range(4)]
        assert [(r["ok"], r["reason"], r["can_pin"]) for r in rest] == [
            (True, None, False),
            (True, None, True),
            (True, None, False),
            (False, "unreachable", False),
        ]
        assert rest[-1]["certificate"] is None and rest[-1]["pem"] is None
    finally:
        control.state.workflows.handlers.pop(SERVER_CERTIFICATE_WORKFLOW)
    assert len({inp.request_id for inp in seen}) == 5
    r = await control.client.post(url, headers=org["headers"])  # nobody answers
    assert r.status_code == 503 and r.json()["type"].endswith("/certificate-unavailable")
    read = [d for a, d in await audit_of(control, org["id"]) if a == "source.certificate_read"]
    assert read == [{"ok": True, "reason": None}] * 4 + [{"ok": False, "reason": "unreachable"}]


# ------------------------------------------------------------------------------------- a key pair DCS makes (ADR-0174)
def keyed(**over: Any) -> dict[str, Any]:
    settings = {"project": "shop"}
    return (
        body(
            connector="icehouse",
            auth_type="generated_key_pair",
            settings=settings,
            credentials={},
            name="Cold store",
        )
        | over
    )


async def test_dcs_makes_the_key_of_a_source_that_signs_in_with_one(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    form = (await control.client.get("/v1/connectors/icehouse", headers=org["headers"])).json()["auth"]
    assert [(a["type"], a["fields"], a["help"]) for a in form] == [
        ("generated_key_pair", [], "Run the snippet.")
    ]
    r = await control.client.post(
        "/v1/sources", json=keyed(credentials={"private_key": "mine"}), headers=org["headers"]
    )
    assert r.status_code == 422 and r.json()["errors"] == [
        "/credentials: DCS makes this source's key pair itself"
    ]
    assert worker.pairs == []

    r = await control.client.post("/v1/sources", json=keyed(), headers=org["headers"])
    assert r.status_code == 201, r.text
    src, first = r.json(), r.json()["database"]
    assert (src["status"], first["credential"], first["public_key"]) == ("active", True, "PUBLIC1")
    asked = [
        (wid, queue)
        for name, _, wid, queue in control.state.workflows.started
        if name == MAKE_KEY_PAIR_WORKFLOW and org["tenant"] in wid  # other tests ask too, in any order
    ]
    # one ID per source: two who ask at once get one pair
    assert asked == [(f"wf:key-pair:{org['tenant']}:{src['id']}", ACQUIRE_TASK_QUEUE)]

    url = f"/v1/sources/{src['id']}/key-pair"
    r = await control.client.post(url, headers=org["headers"])
    assert r.status_code == 200 and r.json()["database"]["public_key"] == "PUBLIC2", r.text
    for sent in ({}, {"private_key": "mine"}):  # its owner sends none, ever
        r = await patch(control, org, src, {"credentials": sent})
        assert r.status_code == 422 and r.json()["errors"] == [
            "/credentials: DCS makes this source's key pair itself"
        ]
    assert len(worker.pairs) == 2 and worker.fields == []
    kept = [d for a, d in await audit_of(control, org["id"]) if a == "source.credential_stored"]
    assert kept == [
        {"kind": "source_auth", "fields": 1, "rotated": False},
        {"kind": "source_auth", "fields": 1, "rotated": True},
    ]


async def test_only_the_key_dcs_holds_is_shown(control: Any, org: dict[str, Any], worker: Worker) -> None:
    src = (await control.client.post("/v1/sources", json=keyed(), headers=org["headers"])).json()
    url = f"/v1/sources/{src['id']}"
    handlers = control.state.workflows.handlers

    async def lost(inp: MakeKeyPairInput) -> None:  # made and stored, but its answer came too late
        await worker.make_pair(inp)

    handlers[MAKE_KEY_PAIR_WORKFLOW] = lost
    r = await control.client.post(f"{url}/key-pair", headers=org["headers"])
    assert r.status_code == 503 and r.json()["type"].endswith("/key-pair-not-made")
    shown = (await control.client.get(url, headers=org["headers"])).json()["database"]
    assert (shown["public_key"], shown["credential"]) == (None, True)

    answers: list[MakeKeyPairResult] = []

    async def late(
        inp: MakeKeyPairInput,
    ) -> MakeKeyPairResult:  # another pair is made before this answer is kept
        answers.extend([await worker.make_pair(inp), await worker.make_pair(inp)])
        async with control.state.db.platform_tx() as s:
            source = await s.get(Source, uuid.UUID(inp.source_id))
            newest = {"public_key": answers[1].public_key, "stored_at": answers[1].stored_at}
            source.config = source.config | {"key_pair": newest}
        return answers[0]

    handlers[MAKE_KEY_PAIR_WORKFLOW] = late
    r = await control.client.post(f"{url}/key-pair", headers=org["headers"])
    assert r.status_code == 200 and r.json()["database"]["public_key"] == answers[1].public_key


async def test_a_source_whose_key_was_not_made_is_withdrawn(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    control.state.workflows.handlers.pop(MAKE_KEY_PAIR_WORKFLOW)
    r = await control.client.post("/v1/sources", json=keyed(), headers=org["headers"])
    assert r.status_code == 503 and r.json()["type"].endswith("/key-pair-not-made")
    listed = await control.client.get("/v1/sources", params={"channel": "database"}, headers=org["headers"])
    assert listed.json() == []
    control.state.workflows.handlers[MAKE_KEY_PAIR_WORKFLOW] = worker.make_pair
    r = await control.client.post(
        "/v1/sources", json=keyed(), headers=org["headers"]
    )  # its name is free again
    assert r.status_code == 201, r.text


async def test_a_new_key_lets_a_source_run_again(control: Any, org: dict[str, Any], worker: Worker) -> None:
    plain = await connected(control, org)
    r = await control.client.post(f"/v1/sources/{plain['id']}/key-pair", headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("/no-key-pair")
    src = (await control.client.post("/v1/sources", json=keyed(), headers=org["headers"])).json()

    async def be(status: str) -> None:
        async with control.state.db.platform_tx() as s:
            await s.execute(update(Source).where(Source.id == uuid.UUID(src["id"])).values(status=status))

    url = f"/v1/sources/{src['id']}/key-pair"
    await be("needs_reauth")
    r = await control.client.post(url, headers=org["headers"])
    assert r.status_code == 200 and r.json()["status"] == "active", r.text
    assert (await audit_of(control, org["id"]))[-1] == ("source.updated", {"status": "active"})
    await be("paused")
    r = await control.client.post(url, headers=org["headers"])
    assert r.status_code == 200 and r.json()["status"] == "paused"
    assert len(worker.pairs) == 3


# ------------------------------------------------------------------------------- behind an SSH server (ADR-0175)
HOST_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBiHoeyrNSpKH6JypcB3h1+SOt4QKhjm9rM8OdyCkL2G"
OTHER_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMk7l3cdBAAvIFpjWDpLtdNzRyIgk1Yhq6VcSHMgR0LJ"
GATE = {"mode": "tunnel", "host": "ssh.shop.example", "port": 2222, "user": "dcs"}
CREDENTIALS = {"user": "dcs_reader", "password": PASSWORD}


def inner(**over: Any) -> dict[str, Any]:
    return {
        "connector": "deepbase",
        "name": "Back office",
        "settings": {"host": "db.shop.internal", "port": 5432, "database": "shop"},
        "ssh": GATE,
    } | over


async def kinds(control: Any, src: dict[str, Any]) -> set[str]:
    async with control.state.db.platform_tx() as s:
        of = select(Credential.kind).where(Credential.source_id == uuid.UUID(src["id"]))
        return set((await s.scalars(of)).all())


async def test_a_database_behind_an_ssh_server_shows_what_its_owner_gives_the_server(
    control: Any, org: dict[str, Any], worker: Worker, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    src = await connected(control, org, **inner())
    assert [p.kind for p in worker.pairs] == [SSH_KEY_KIND]
    assert await kinds(control, src) == {SOURCE_AUTH_KIND, SSH_KEY_KIND}
    # the password is for the database as this server knows it, and for no other
    assert worker.hosts == ['{"@ssh": "ssh.shop.example", "host": "db.shop.internal"}']
    assert src["database"]["ssh"] == {
        "host": "ssh.shop.example",
        "port": 2222,
        "user": "dcs",
        "host_key": None,
        "public_key": "PUBLIC1",
        "authorized_key": 'restrict,port-forwarding,permitopen="db.shop.internal:5432",command="exit 1" '
        "PUBLIC1 dcs",
    }
    r = await control.client.get(f"/v1/sources/{src['id']}", headers=org["headers"])
    assert r.json()["database"] == src["database"]
    created, *credentials = await audit_of(control, org["id"])
    assert created[1]["ssh"] is True
    assert credentials == [
        ("source.credential_stored", {"kind": SSH_KEY_KIND, "fields": 1, "rotated": False}),
        ("source.credential_stored", {"kind": SOURCE_AUTH_KIND, "fields": 2, "rotated": False}),
    ]
    assert "shop.example" not in json.dumps([created, *credentials])
    assert "ssh.shop.example" not in caplog.text and "PUBLIC1" not in caplog.text

    # another pair, at once in place of the first; it says nothing about the database's sign-in
    r = await control.client.post(f"/v1/sources/{src['id']}/key-pair", headers=org["headers"])
    assert r.status_code == 200 and r.json()["database"]["ssh"]["public_key"] == "PUBLIC2", r.text
    assert r.json()["database"]["public_key"] is None and worker.pairs[-1].kind == SSH_KEY_KIND

    # one the worker made whose answer never came back: the old half is not shown as the one DCS holds
    await worker.make_pair(worker.pairs[-1])
    r = await control.client.get(f"/v1/sources/{src['id']}", headers=org["headers"])
    assert (r.json()["database"]["ssh"]["public_key"], r.json()["database"]["ssh"]["authorized_key"]) == (
        None,
        None,
    )


@pytest.mark.parametrize(
    ("over", "error"),
    [
        (
            {"connector": "stonebase", "settings": {"host": "db", "database": "shop"}},
            "/ssh: DCS does not reach",
        ),
        ({"ssh": GATE | {"host_key": "ssh-ed25519 AAAA"}}, "/ssh/host_key: This is not a valid public key."),
        ({"ssh": GATE | {"host_key": "ssh-dss AAAA"}}, "/ssh/host_key: Use an Ed25519"),
        (
            {"settings": {"host": 'db",no-pty', "port": 5432, "database": "shop"}},
            "/settings/host: a server's name",
        ),
    ],
)
async def test_an_ssh_server_that_does_not_fit_is_refused(
    control: Any, org: dict[str, Any], worker: Worker, over: dict[str, Any], error: str
) -> None:
    r = await control.client.post("/v1/sources", json=body(**inner(**over)), headers=org["headers"])
    assert r.status_code == 422, r.text
    assert any(e.startswith(error) for e in r.json()["errors"]), r.text
    assert (worker.pairs, worker.fields) == ([], [])


@pytest.mark.parametrize(
    "ssh",
    [
        {"mode": "tunnel"},
        {"mode": "tunnel", "host": "ssh.shop.example"},
        {"mode": "direct", "host": "ssh.shop.example", "user": "dcs"},
        {"mode": "direct", "host_key": HOST_KEY},
        GATE | {"host": "ssh.shop.example -oProxyCommand=x"},
        GATE | {"user": "dcs\n"},
        GATE | {"port": 0},
        GATE | {"password": "x"},
    ],
)
async def test_an_ssh_server_is_named_in_full_and_plainly(
    control: Any, org: dict[str, Any], worker: Worker, ssh: dict[str, Any]
) -> None:
    r = await control.client.post("/v1/sources", json=body(**inner(ssh=ssh)), headers=org["headers"])
    assert r.status_code == 422 and worker.pairs == [], r.text


async def test_the_host_key_is_shown_then_confirmed_and_stays_with_its_server(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    src = await connected(control, org, **inner())
    url, seen = f"/v1/sources/{src['id']}/ssh-host-key", list[ServerCertificateInput]()
    shows = [HOST_KEY, None, "ssh-rsa AAAA"]

    async def show(inp: ServerCertificateInput) -> ServerCertificateResult:
        seen.append(inp)
        line = shows[len(seen) - 1]
        if line is None:
            return ServerCertificateResult(False, "ssh_unreachable")
        return await sealed_answer(control, inp, line.encode())

    fingerprint = parse_public_key(HOST_KEY).fingerprint
    key = {"algorithm": "ssh-ed25519", "fingerprint": fingerprint, "key": HOST_KEY}
    control.state.workflows.handlers[SERVER_CERTIFICATE_WORKFLOW] = show
    try:
        shown = [(await control.client.post(url, headers=org["headers"])).json() for _ in range(3)]
    finally:
        control.state.workflows.handlers.pop(SERVER_CERTIFICATE_WORKFLOW)
    none = {"ok": False, "reason": "ssh_unreachable", "host_key": None}
    assert shown == [{"ok": True, "reason": None, "host_key": key}, none, none]
    assert {inp.of for inp in seen} == {"ssh"}
    assert (await stored(control, src)).config["ssh"].get("host_key") is None  # nothing is trusted by looking

    r = await patch(control, org, src, {"ssh": GATE | {"host_key": f"{HOST_KEY} root@gate"}})
    assert r.status_code == 200 and r.json()["database"]["ssh"]["host_key"] == key, r.text
    assert (await stored(control, src)).config["ssh"]["host_key"] == HOST_KEY  # without its comment
    events = await audit_of(control, org["id"])
    assert events[-1] == ("source.updated", {"ssh": "tunnel", "host_key": fingerprint})
    assert [d for a, d in events if a == "source.host_key_read"] == [
        {"ok": True, "reason": None, "host_key": fingerprint},
        {"ok": False, "reason": "ssh_unreachable", "host_key": None},
        {"ok": False, "reason": "ssh_unreachable", "host_key": None},
    ]

    # another user there: the same server, the same key pair
    r = await patch(control, org, src, {"ssh": GATE | {"user": "tunnel"}})
    assert (r.json()["database"]["ssh"]["user"], r.json()["database"]["ssh"]["host_key"]) == ("tunnel", key)
    assert (await stored(control, src)).config.get("settings_at") is None and len(worker.pairs) == 1
    # another port: perhaps another server, and another database behind it
    await looked(control, org, src)
    r = await patch(control, org, src, {"ssh": GATE | {"port": 22}})
    assert r.status_code == 200 and r.json()["database"]["ssh"]["host_key"] is None, r.text
    assert (await stored(control, src)).config["settings_at"] and await row_of(control, src) is None
    assert r.json()["database"]["ssh"]["public_key"] == "PUBLIC1"  # DCS's own key goes along


async def test_the_password_is_typed_again_for_another_way_to_the_database(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    """Which machine a host's name means is for the SSH server to say (ADR-0175)."""
    again = ["/ssh/host: type the credential again too: DCS would send it to another host"]
    direct = inner()
    direct.pop("ssh")
    src = await connected(control, org, **direct)
    assert worker.pairs == [] and src["database"]["ssh"] is None
    r = await control.client.post(f"/v1/sources/{src['id']}/key-pair", headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("/no-key-pair")
    r = await control.client.post(f"/v1/sources/{src['id']}/ssh-host-key", headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("/no-ssh-server")

    r = await patch(control, org, src, {"ssh": GATE})
    assert r.status_code == 422 and r.json()["errors"] == again and worker.pairs == []
    r = await patch(control, org, src, {"ssh": GATE | {"host_key": HOST_KEY}, "credentials": CREDENTIALS})
    assert r.status_code == 200 and r.json()["database"]["ssh"]["public_key"] == "PUBLIC1", r.text
    r = await patch(control, org, src, {"ssh": GATE | {"host": "SSH.shop.example."}})  # the same one
    assert r.status_code == 200 and r.json()["database"]["ssh"]["host_key"] is not None, r.text

    for elsewhere in (GATE | {"host": "ssh.elsewhere.example"}, {"mode": "direct"}):
        r = await patch(control, org, src, {"ssh": elsewhere})
        assert r.status_code == 422 and r.json()["errors"] == again
    async with control.state.db.platform_tx() as s:  # nor under a sync
        await s.execute(
            insert(SyncRun).values(
                org_id=uuid.UUID(org["id"]),
                source_id=uuid.UUID(src["id"]),
                trigger="manual",
                status="running",
                stats={},
            )
        )
    r = await patch(control, org, src, {"ssh": {"mode": "direct"}, "credentials": CREDENTIALS})
    assert r.status_code == 409 and r.json()["type"].endswith("/sync-running"), r.text
    async with control.state.db.platform_tx() as s:
        await s.execute(update(SyncRun).values(status="succeeded"))

    r = await patch(control, org, src, {"ssh": {"mode": "direct"}, "credentials": CREDENTIALS})
    assert r.status_code == 200 and r.json()["database"]["ssh"] is None, r.text
    assert await kinds(control, src) == {SOURCE_AUTH_KIND}  # DCS's key to the server is gone with it
    assert worker.hosts[-1] == '{"host": "db.shop.internal"}'
    assert (await audit_of(control, org["id"]))[-1] == ("source.updated", {"ssh": "direct"})
    r = await patch(control, org, src, {"settings": inner()["settings"] | {"host": "a b"}})
    assert r.status_code == 422 and "/settings/host" in r.json()["errors"][0]


async def test_a_key_that_was_not_made_changes_nothing(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    handlers = control.state.workflows.handlers
    make = handlers.pop(MAKE_KEY_PAIR_WORKFLOW)
    r = await control.client.post("/v1/sources", json=body(**inner()), headers=org["headers"])
    assert r.status_code == 503 and r.json()["type"].endswith("/key-pair-not-made")
    assert (await control.client.get("/v1/sources", headers=org["headers"])).json() == []
    direct = inner()
    direct.pop("ssh")
    src = await connected(control, org, **direct)
    r = await patch(control, org, src, {"ssh": GATE, "credentials": CREDENTIALS})
    assert r.status_code == 503 and len(worker.fields) == 1  # nor was the password sent on for another way
    assert "ssh" not in (await stored(control, src)).config
    handlers[MAKE_KEY_PAIR_WORKFLOW] = make


async def test_a_stopped_source_runs_again_once_its_new_host_key_is_confirmed(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    src = await connected(control, org, **inner(ssh=GATE | {"host_key": HOST_KEY}))
    async with control.state.db.platform_tx() as s:
        await s.execute(update(Source).where(Source.id == uuid.UUID(src["id"])).values(status="error"))
    r = await patch(control, org, src, {"ssh": GATE | {"user": "tunnel"}})  # says nothing about the key
    assert r.status_code == 409 and r.json()["type"].endswith("/source-not-editable")
    r = await control.client.post(f"/v1/sources/{src['id']}/key-pair", headers=org["headers"])
    assert r.status_code == 200 and r.json()["status"] == "error"  # DCS's own key is not the server's
    r = await patch(control, org, src, {"ssh": GATE | {"host_key": OTHER_KEY}})
    assert r.status_code == 200 and r.json()["status"] == "active", r.text
    assert (await audit_of(control, org["id"]))[-1] == (
        "source.updated",
        {"status": "active", "ssh": "tunnel", "host_key": parse_public_key(OTHER_KEY).fingerprint},
    )


async def test_the_form_names_the_addresses_to_let_in(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    actor = Actor.system("test")
    listed = ["13.232.10.20", "13.232.10.32/28"]
    await control.state.config.set(egress_addresses_key("ap-south-1"), listed, actor=actor)
    await control.state.config.set(egress_addresses_key("eu-west-2"), ["18.130.10.20"], actor=actor)
    try:
        out = (await control.client.get("/v1/connectors/stonebase", headers=org["headers"])).json()
        assert out["database"]["addresses"] == listed  # the organisation's own region's, and no other's
        every = (await control.client.get("/v1/connectors", headers=org["headers"])).json()
        assert {c["connector"]: (c["database"] or {}).get("addresses") for c in every}["stonebase"] == listed
    finally:
        for region in ("ap-south-1", "eu-west-2"):
            await control.state.config.reset(egress_addresses_key(region), actor=actor)


# ------------------------------------------------------------- one that a paired machine reads (ADR-0178)
SHOP = {"id": str(uuid.uuid4()), "adapter": "sql", "label": "Billing", "state": "ready", "engine": "postgres"}
OLD_SHOP = {**SHOP, "id": str(uuid.uuid4()), "label": "Billing, last year"}
STOCK = {**SHOP, "id": str(uuid.uuid4()), "label": "Stock", "engine": "oracle"}


@pytest.fixture
async def office(control: Any, cluster: Any, org: dict[str, Any], worker: Worker) -> uuid.UUID:
    await seed_connector(cluster, NEARBY)
    return await seed_agent(cluster, org["id"], resources=[SHOP, OLD_SHOP, STOCK])


async def in_the_office(control: Any, org: dict[str, Any], agent: uuid.UUID, **over: Any) -> dict[str, Any]:
    sent = {"channel": "bridge", "name": "Billing", "agent_id": str(agent), "resource_id": SHOP["id"]} | over
    r = await control.client.post("/v1/sources", json=sent, headers=org["headers"])
    assert r.status_code == 201, r.text
    return r.json()  # type: ignore[no-any-return]


def schedules_of(control: Any) -> tuple[ss.SourceScheduleActivities, FakeSchedules]:
    fake = FakeSchedules()
    acts = ss.SourceScheduleActivities(
        control.state.db, control.state.config, MemoryPublisher(), MemoryMailer(), client=lambda: fake
    )
    return acts, fake


async def test_a_database_in_an_office_is_looked_into_and_its_tables_synced(
    control: Any, org: dict[str, Any], worker: Worker, office: uuid.UUID, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    src = await in_the_office(control, org, office)
    assert (src["channel"], src["status"], src["database"]) == ("bridge", "active", None)
    assert src["bridge"] == {
        "adapter": "sql",
        "agent_id": str(office),
        "resource_id": SHOP["id"],
        "company": None,
        "from_day": None,
        "engine": "postgres",
        "tables": [],
        "machine": {
            "hostname": "ACCOUNTS-PC",
            "label": "Billing",
            "online": True,
            "paused": False,
            "state": "ready",
        },
    }
    row = await stored(control, src)
    assert row.catalog_id == "postgres" and row.config == {
        "adapter": "sql",
        "agent_id": str(office),
        "resource_id": SHOP["id"],
        "settings": {},
        "tables": [],
    }
    assert worker.fields == []  # no credential: the machine holds it
    (machine,) = (await control.client.get("/v1/bridge/agents", headers=org["headers"])).json()
    assert {r["label"]: r["source_id"] for r in machine["resources"]} == {
        "Billing": src["id"],
        "Billing, last year": None,
        "Stock": None,
    }

    url = f"/v1/sources/{src['id']}"
    r = await control.client.post(f"{url}/sync", headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("/no-tables")
    r = await patch(control, org, src, {"tables": [{"stream": "salary_slips"}]})
    assert r.status_code == 409 and r.json()["type"].endswith("/tables-not-found-yet")
    out = await looked(control, org, src)
    assert (out["connector"], out["streams"], out["looking"]) == ("postgres", [], False)
    assert worker.looks == [DiscoverSourceInput(org["id"], org["tenant"], src["id"], bridge=True)]
    assert [t["stream"] for t in out["tables"]["tables"]] == ["salary_slips", "day_book", "dues_view"]

    r = await patch(control, org, src, {"tables": [{"stream": "salary_slips", "cursor": "employee"}]})
    assert r.status_code == 422, r.text
    assert r.json()["errors"] == ["/tables/0/cursor: not a column changes can be read by"]
    chosen = [{"stream": "salary_slips", "cursor": "updated_at", "key": []}]
    r = await patch(control, org, src, {"tables": chosen})
    assert r.status_code == 200 and r.json()["bridge"]["tables"] == chosen, r.text
    one = (await control.client.get(f"{url}/tables/salary_slips", headers=org["headers"])).json()
    assert one["choice"] == chosen[0] and one["columns"][0]["name"] == "id"

    r = await control.client.post(f"{url}/sync", json={"full_refresh": ["sql"]}, headers=org["headers"])
    assert r.status_code == 422 and r.json()["errors"] == ["/full_refresh/0: not one of the source's tables"]
    again = {"full_refresh": ["salary_slips"]}
    r = await control.client.post(f"{url}/sync", json=again, headers=org["headers"])
    assert r.status_code == 202, r.text
    wf = sync_workflow_id(org["tenant"], src["id"])
    [(_, arg, _, queue)] = [
        x for x in control.state.workflows.started if x[0] == SYNC_SOURCE_WORKFLOW and x[2] == wf
    ]
    assert queue == ACQUIRE_TASK_QUEUE
    assert arg == SyncSourceInput(org["id"], org["tenant"], src["id"], r.json()["id"], ["salary_slips"])

    events = await audit_of(control, org["id"])
    assert events == [
        (
            "source.created",
            {"channel": "bridge", "adapter": "sql", "agent_id": str(office), "engine": "postgres"},
        ),
        ("source.discovered", {"ok": True, "reason": None, "tables": 3, "left_out": 2}),
        ("source.updated", {"tables": 1}),
        ("source.sync_requested", {"sync_run_id": r.json()["id"], "full_refresh": 1}),
    ]
    written = caplog.text + " ".join(str(rec.__dict__) for rec in caplog.records)
    assert "employee" not in written and "Billing" not in written


async def test_a_machine_that_would_not_answer_is_not_asked_about_its_database(
    control: Any, cluster: Any, org: dict[str, Any], worker: Worker, office: uuid.UUID
) -> None:
    src = await in_the_office(control, org, office)
    first = (await looked(control, org, src))["tables"]
    hour_ago = datetime.now(UTC) - timedelta(hours=1)
    for values, reason in (
        ({"paused": True}, "agent_paused"),
        ({"last_seen_at": hour_ago}, "agent_offline"),
    ):
        there = await seed_agent(cluster, org["id"], resources=[SHOP], **values)
        async with control.state.db.platform_tx() as s:
            config = (await stored(control, src)).config | {"agent_id": str(there)}
            await s.execute(update(Source).where(Source.id == uuid.UUID(src["id"])).values(config=config))
        out = await looked(control, org, src)
        assert out["looking"] is False and out["tables"] == first | {"reason": reason}  # what was found stays
        assert (await audit_of(control, org["id"]))[-1] == (
            "source.discovered",
            {"ok": False, "reason": reason, "tables": 0, "left_out": 0},
        )
    assert len(worker.looks) == 1
    held = (await control.client.get(f"/v1/sources/{src['id']}/tables", headers=org["headers"])).json()
    assert held == first  # it was not looked at: only that answer says why

    for path in ("/discover", "/sync"):  # its owner took it off the list there, or the computer was removed
        gone = await seed_agent(cluster, org["id"], resources=[STOCK])
        for agent_id, slug in ((str(gone), "resource-not-offered"), (str(uuid.uuid4()), "agent-revoked")):
            async with control.state.db.platform_tx() as s:
                config = (await stored(control, src)).config | {"agent_id": agent_id}
                await s.execute(update(Source).where(Source.id == uuid.UUID(src["id"])).values(config=config))
            r = await control.client.post(f"/v1/sources/{src['id']}{path}", headers=org["headers"])
            assert r.status_code == 409 and r.json()["type"].endswith(f"/{slug}"), r.text
    assert len(worker.looks) == 1


async def test_a_database_in_an_office_is_read_once_and_may_be_another_of_its_kind(
    control: Any, cluster: Any, org: dict[str, Any], worker: Worker, office: uuid.UUID
) -> None:
    src = await in_the_office(control, org, office)
    sent = {"channel": "bridge", "name": "Twice", "agent_id": str(office), "resource_id": SHOP["id"]}
    r = await control.client.post("/v1/sources", json=sent, headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("/database-already-read")
    assert r.json()["source_id"] == src["id"]
    r = await control.client.post(
        "/v1/sources", json=sent | {"resource_id": STOCK["id"]}, headers=org["headers"]
    )
    assert r.status_code == 422
    assert r.json()["errors"] == ["/resource_id: not a kind of database this release reads"]

    await looked(control, org, src)
    chosen = [{"stream": "salary_slips", "cursor": "updated_at", "key": []}]
    assert (await patch(control, org, src, {"tables": chosen})).status_code == 200
    here = {"agent_id": str(office), "resource_id": SHOP["id"]}
    r = await patch(control, org, src, {"bridge": here, "tables": chosen})  # as it is
    assert r.status_code == 200 and "settings_at" not in (await stored(control, src)).config
    for where, errors in (
        ({**here, "resource_id": STOCK["id"]}, ["/bridge/resource_id: another kind of database"]),
        ({**here, "from_day": "2024-04-01"}, ["/bridge/from_day: only a Tally has one"]),
    ):
        r = await patch(control, org, src, {"bridge": where})
        assert r.status_code == 422 and r.json()["errors"] == errors, r.text
    there = {**here, "resource_id": OLD_SHOP["id"]}
    r = await patch(control, org, src, {"bridge": there, "tables": chosen})
    assert r.json()["errors"] == ["/tables: choose them after the settings have changed"]

    r = await control.client.post(f"/v1/sources/{src['id']}/sync", headers=org["headers"])
    assert r.status_code == 202, r.text
    r = await patch(control, org, src, {"bridge": there})
    assert r.status_code == 409 and r.json()["type"].endswith("/sync-running")
    async with control.state.db.platform_tx() as s:
        await s.execute(
            update(SyncRun).where(SyncRun.source_id == uuid.UUID(src["id"])).values(status="succeeded")
        )
    r = await patch(control, org, src, {"bridge": there})
    assert r.status_code == 200 and r.json()["bridge"]["machine"]["label"] == "Billing, last year", r.text
    config = (await stored(control, src)).config
    # another database: read whole from now on, and what the one before held is forgotten
    assert datetime.fromisoformat(config["settings_at"]) <= datetime.now(UTC)
    assert config["tables"] == chosen and await row_of(control, src) is None
    assert (await audit_of(control, org["id"]))[-1] == (
        "source.updated",
        {"bridge": {"agent_id": str(office)}},
    )
    second = await in_the_office(control, org, office, name="Billing now")
    r = await patch(control, org, second, {"bridge": there})
    assert r.status_code == 409 and r.json()["source_id"] == src["id"]


async def test_an_access_file_or_a_data_source_is_such_a_database(
    control: Any, cluster: Any, org: dict[str, Any], worker: Worker
) -> None:
    """What a driver on the computer reads (ADR-0180): its connector is ``odbc``, whatever the driver is for."""
    await seed_connector(cluster, ODBC)
    await seed_connector(cluster, NEARBY)
    file = {**SHOP, "id": str(uuid.uuid4()), "adapter": "odbc", "label": "billing.mdb", "engine": None}
    dsn = {**file, "id": str(uuid.uuid4()), "label": "Old ERP"}
    office = await seed_agent(cluster, org["id"], resources=[SHOP, file, dsn])
    src = await in_the_office(control, org, office, resource_id=file["id"])
    made = src["bridge"]
    assert (made["adapter"], made["engine"], made["tables"]) == ("odbc", "odbc", [])
    assert made["company"] is made["from_day"] is None
    row = await stored(control, src)
    assert (row.catalog_id, row.config["tables"]) == ("odbc", [])

    out = await looked(control, org, src)
    assert (out["connector"], len(out["tables"]["tables"])) == ("odbc", 3)
    chosen = [{"stream": "salary_slips", "cursor": "updated_at", "key": []}]
    r = await patch(control, org, src, {"tables": chosen})
    assert r.status_code == 200 and r.json()["bridge"]["tables"] == chosen, r.text
    twice = {"channel": "bridge", "name": "Twice", "agent_id": str(office), "resource_id": file["id"]}
    r = await control.client.post("/v1/sources", json=twice, headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("/database-already-read")
    where = {"agent_id": str(office), "resource_id": SHOP["id"]}  # one the agent reads itself
    r = await patch(control, org, src, {"bridge": where})
    assert r.status_code == 422
    assert r.json()["errors"] == [
        "/bridge/resource_id: not an Access file or a data source that computer lets DCS read"
    ]
    r = await patch(control, org, src, {"bridge": {**where, "resource_id": dsn["id"]}})
    assert r.status_code == 200 and r.json()["bridge"]["machine"]["label"] == "Old ERP", r.text
    assert "settings_at" in (await stored(control, src)).config  # read whole from now on

    r = await control.client.post(f"/v1/sources/{src['id']}/sync", headers=org["headers"])
    assert r.status_code == 202, r.text
    assert worker.fields == []

    # It is nothing DCS signs in to itself: S-03 and S-04 do not offer it, and no database source is made of it.
    every = (await control.client.get("/v1/connectors", headers=org["headers"])).json()
    assert "odbc" not in {c["connector"] for c in every} and "postgres" in {c["connector"] for c in every}
    assert (await control.client.get("/v1/connectors/odbc", headers=org["headers"])).status_code == 404
    for channel in ("database", "api"):
        sent = {"channel": channel, "name": "Direct", "connector": "odbc", "auth_type": "basic"}
        more: dict[str, Any] = {"settings": {}, "credentials": {"password": "x"}}
        r = await control.client.post("/v1/sources", json=sent | more, headers=org["headers"])
        assert r.status_code == 422, r.text
        assert r.json()["errors"] == ["/connector: read on a paired computer, by DCS Bridge"]


async def test_a_database_in_an_office_syncs_at_night_once_its_tables_are_chosen(
    control: Any, org: dict[str, Any], worker: Worker, office: uuid.UUID
) -> None:
    src = await in_the_office(control, org, office)
    assert src["schedule"]["every_minutes"] == src["schedule"]["default_minutes"] == 1440
    acts, fake = schedules_of(control)
    run, firing = ActivityEnvironment().run, ScheduledSyncInput(org["id"], org["tenant"], src["id"])
    await run(acts.sync, SourceSchedulesInput(org["id"], org["tenant"]))
    held = fake.schedules[sync_schedule_id(org["tenant"], src["id"])].spec.intervals[0]  # type: ignore[attr-defined]
    assert held.every == timedelta(days=1) and timedelta(hours=1) <= held.offset < timedelta(hours=5)
    assert await run(acts.scheduled_sync, firing) == ScheduledSync(reason="no_tables")
    await looked(control, org, src)
    await patch(control, org, src, {"tables": [{"stream": "salary_slips"}]})
    made = await run(acts.scheduled_sync, firing)
    async with control.state.db.platform_tx() as s:
        queued = await s.get(SyncRun, uuid.UUID(made.sync_run_id))
        assert queued is not None and queued.stats == {HOLD_MINUTES: 240}
        assert await ss.syncs_under_way(s, uuid.UUID(org["id"])) == 0  # the machine reads, not DCS
        await s.execute(update(SyncRun).where(SyncRun.id == queued.id).values(status="succeeded"))
        await s.execute(
            update(Source).where(Source.id == uuid.UUID(src["id"])).values(catalog_id="withdrawn")
        )
    assert await run(acts.scheduled_sync, firing) == ScheduledSync(reason="connector_not_shipped")
    r = await control.client.post(f"/v1/sources/{src['id']}/sync", headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("/connector-not-shipped")


async def test_who_reaches_a_database_in_an_office(
    control: Any, org: dict[str, Any], worker: Worker, office: uuid.UUID
) -> None:
    src = await in_the_office(control, org, office)
    await looked(control, org, src)
    url = f"/v1/sources/{src['id']}"
    manager = await member(control, org, "data_manager")
    held = await control.client.get(f"{url}/tables", headers=manager)
    assert held.status_code == 200 and len(held.json()["tables"]) == 3
    viewer = await member(control, org, "viewer")
    for method, path in (("GET", "/tables"), ("GET", "/tables/salary_slips"), ("POST", "/discover")):
        r = await control.client.request(method, f"{url}{path}", headers=viewer)
        assert r.status_code == 403 and r.json()["permission"] == "sources:read", path
    for path in ("/check", "/certificate", "/key-pair", "/ssh-host-key"):  # the machine signs in, not DCS
        assert (await control.client.post(f"{url}{path}", headers=org["headers"])).status_code == 409, path

    token, other = await control.signup(f"Other Stones {uuid.uuid4().hex[:6]}", "IN")
    stranger = control.auth(token, other["id"])
    for method, path, sent in (
        ("GET", "", None),
        ("GET", "/tables", None),
        ("GET", "/tables/salary_slips", None),
        ("POST", "/discover", None),
        ("POST", "/sync", None),
        ("PATCH", "", {"tables": [{"stream": "salary_slips"}]}),
        ("PATCH", "", {"bridge": {"agent_id": str(office), "resource_id": OLD_SHOP["id"]}}),
    ):
        r = await control.client.request(method, f"{url}{path}", json=sent, headers=stranger)
        assert r.status_code == 404, (method, path, r.text)
    sent = {"channel": "bridge", "name": "Ours", "agent_id": str(office), "resource_id": SHOP["id"]}
    r = await control.client.post("/v1/sources", json=sent, headers=stranger)
    assert r.status_code == 422 and r.json()["errors"] == ["/agent_id: not one of the paired computers"]
    assert len(worker.looks) == 1


# ------------------------------------------------------------------------------------- who
async def test_who_may_look_into_a_database_and_who_may_read_its_tables(
    control: Any, org: dict[str, Any], worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = await connected(control, org)
    await looked(control, org, src)
    url = f"/v1/sources/{src['id']}"
    manager = await member(control, org, "data_manager")
    assert (await control.client.get(f"{url}/tables", headers=manager)).status_code == 200
    assert (await control.client.post(f"{url}/discover", headers=manager)).status_code == 200
    assert len(worker.looks) == 2
    viewer = await member(control, org, "viewer")
    for method, path, needs in (
        ("GET", "/tables", "sources:read"),
        ("GET", "/tables/day_book", "sources:read"),
        ("POST", "/discover", "sources:read"),
        ("POST", "/certificate", "sources:write"),
        ("POST", "/key-pair", "sources:write"),
        ("POST", "/ssh-host-key", "sources:write"),
        ("PATCH", "", "sources:write"),
    ):
        sent = {"tables": []} if method == "PATCH" else None
        r = await control.client.request(method, f"{url}{path}", json=sent, headers=viewer)
        assert r.status_code == 403 and r.json()["permission"] == needs, (method, path, r.text)
    # A look puts load on the owner's database, so reading sources is not enough (no role today only reads them).
    monkeypatch.setattr(OrgContext, "has", lambda ctx, p: p != "sources:write" and p in ctx.permissions)
    assert (await control.client.get(f"{url}/tables", headers=org["headers"])).status_code == 200
    r = await control.client.post(f"{url}/discover", headers=org["headers"])
    assert r.status_code == 403 and r.json()["permission"] == "sources:write"
    assert len(worker.looks) == 2


async def test_another_organisation_sees_nothing_of_a_database(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    src = await connected(control, org)
    await looked(control, org, src)
    token, other = await control.signup(f"Other Stones {uuid.uuid4().hex[:6]}", "IN")
    stranger, url = control.auth(token, other["id"]), f"/v1/sources/{src['id']}"
    for method, path, sent in (
        ("GET", "", None),
        ("GET", "/tables", None),
        ("GET", "/tables/salary_slips", None),
        ("PATCH", "", {"tables": [{"stream": "salary_slips"}]}),
        ("POST", "/discover", None),
        ("POST", "/certificate", None),
        ("POST", "/key-pair", None),
        ("POST", "/ssh-host-key", None),
        ("PATCH", "", {"tls": {"mode": "public"}}),
        ("PATCH", "", {"ssh": {"mode": "direct"}}),
        ("POST", "/check", None),
        ("POST", "/sync", None),
    ):
        r = await control.client.request(method, f"{url}{path}", json=sent, headers=stranger)
        assert r.status_code == 404, (method, path, r.text)
    assert len(worker.looks) == 1
    async with control.state.db.org_tx(
        uuid.UUID(other["id"]), None
    ) as s:  # and the database would not show it
        assert (await s.scalars(select(SourceDiscovery.source_id))).all() == []


async def test_only_a_database_has_tables(control: Any, org: dict[str, Any], worker: Worker) -> None:
    api = body(connector="pebbly", channel="api", auth_type="api_key", settings={}, name="Pebbles")
    r = await control.client.post(
        "/v1/sources", json=api | {"credentials": {"api_key": "k"}}, headers=org["headers"]
    )
    assert r.status_code == 201 and r.json()["database"] is None, r.text
    url = f"/v1/sources/{r.json()['id']}"
    for path in ("/tables", "/tables/sales"):
        r = await control.client.get(f"{url}{path}", headers=org["headers"])
        assert r.status_code == 409 and r.json()["type"].endswith("/not-a-database")
    r = await control.client.patch(url, json={"tables": []}, headers=org["headers"])
    assert r.status_code == 422 and r.json()["errors"] == ["/tables: only a database source has tables"]
    r = await control.client.patch(url, json={"tls": {"mode": "public"}}, headers=org["headers"])
    assert r.status_code == 422 and r.json()["errors"] == [
        "/tls: only a database source has a server certificate to trust"
    ]
    r = await control.client.patch(url, json={"ssh": {"mode": "direct"}}, headers=org["headers"])
    assert r.status_code == 422 and r.json()["errors"] == [
        "/ssh: only a database source is reached through an SSH server"
    ]
    r = await control.client.post(f"{url}/certificate", headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("/not-a-database")
    r = await control.client.post(f"{url}/ssh-host-key", headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("/no-ssh-server")
    src = await connected(control, org)
    await looked(control, org, src)
    url = f"/v1/sources/{src['id']}"
    assert (await control.client.get(f"{url}/tables/payroll", headers=org["headers"])).status_code == 404
    assert (await control.client.get(f"{url}/tables/Bad-Name", headers=org["headers"])).status_code == 422
    r = await control.client.post(f"{url}/webhook-secret", headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("/not-an-api-source")


async def test_the_form_of_a_database_comes_with_its_snippet(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    out = (await control.client.get("/v1/connectors/stonebase", headers=org["headers"])).json()
    assert out["streams"] == [] and out["database"] == {
        "engine": "postgres",
        "namespace": "schema",
        "transport": "tls",
        "networks": ["direct"],
        "addresses": [],
        "snippet": {
            "language": "sql",
            "text": "CREATE ROLE {{user}} LOGIN PASSWORD '{{password}}';",
            "help": None,
        },
    }
    assert (await control.client.get("/v1/connectors/pebbly", headers=org["headers"])).json()[
        "database"
    ] is None
