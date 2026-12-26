"""Database sources in the acquire worker (P5-T2a, ADR-0154): checked, looked into and synced as the worker does it,
with the Control DB as ``dcs_control_acquire``, the platform bucket and the registry.

Most tests read ``Lite``, a SQLite shop beside them (``dcs_connector_sdk.sql.testing``); the last syncs a real Postgres
through the egress guard, its host one the deployment names."""

from __future__ import annotations

import base64
import dataclasses
import json
import secrets
import socket
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from pydantic import SecretStr
from sqlalchemy import delete, insert, select, update
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from acquire_worker.activities import Opened, SyncActivities
from acquire_worker.connectors import ConnectorRegistry, load_connectors
from acquire_worker.contracts import (
    SYNC_REFUSED,
    BeginResult,
    CommitInput,
    CommitResult,
    ExtractInput,
    ExtractResult,
)
from acquire_worker.credentials import CredentialActivities
from acquire_worker.databases import for_check, for_discovery, panel_limits, read_whole
from acquire_worker.discovery import DiscoveryActivities
from acquire_worker.ssh_testing import Bastion, bastion, line_of, new_host_key
from control_api.audit import Actor
from control_api.certificates_testing import issue, tls_server
from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.keys import build_key_service
from control_api.models import Credential, Source, SourceDiscovery, SyncRun, SyncState, TenantKey
from control_api.realtime import MemoryPublisher
from control_api.registry import RegistryActivities
from control_api.ssh import USUAL_PORTS, authorized_key
from dcs_connector_postgres import Postgres
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.catalog import from_bytes
from dcs_connector_sdk.sql.connector import Limits, Target
from dcs_connector_sdk.sql.testing import ORDERS, T0, Lite, build, change, nearby
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.types import ResolvedConfig
from dcs_contracts.connector_spec import CREDENTIAL_HOSTS, credential_hosts, takes_ssh
from dcs_contracts.workflows import (
    SERVER_CERTIFICATE_PURPOSE,
    SOURCE_DISCOVERY_PURPOSE,
    SSH_KEY_KIND,
    CheckSourceInput,
    CheckSourceResult,
    DiscoverSourceInput,
    DiscoverSourceResult,
    MakeKeyPairInput,
    RegisterBatchInput,
    ServerCertificateInput,
    ServerCertificateResult,
    SyncSourceInput,
    server_certificate_record,
    sync_workflow_id,
)
from dcs_vault import Sealed, Vault, build_aad
from dcs_vault import TenantKey as VaultTenantKey

BUCKET = "dcs-test"
KEY = "k" * 12


# ------------------------------------------------------------------------------------------------- without a database
def test_a_check_and_a_look_are_held_to_shorter_limits_than_a_sync() -> None:
    panel = Limits(statement_timeout_s=300, lock_timeout_s=10, connect_timeout_s=20, tunnel_timeout_s=20)
    check = for_check(panel)
    assert (check.connect_timeout_s, check.statement_timeout_s, check.lock_timeout_s) == (8, 8, 8)
    # an SSH server in between, the database, one statement: all within the 25 seconds a check has
    assert check.tunnel_timeout_s + check.connect_timeout_s + check.statement_timeout_s < 25
    assert for_discovery(panel) == dataclasses.replace(panel, statement_timeout_s=60)
    strict = Limits(
        statement_timeout_s=5, lock_timeout_s=2, connect_timeout_s=3, tunnel_timeout_s=5
    )  # never longer than the panel's
    assert for_check(strict) == strict == for_discovery(strict)


def test_a_batch_is_full_only_when_every_table_was_read_from_first_row_to_last() -> None:
    earlier = StreamState("2026-03-01T00:00:00", whole_at="2026-03-01T00:00:00+00:00")
    again = StreamState("2026-03-09T00:00:00", whole_at="2026-03-09T00:00:00+00:00")
    moved = StreamState("2026-03-09T00:00:00", whole_at="2026-03-01T00:00:00+00:00")
    part = StreamState(mode="snapshot", position=(7,), whole_at="2026-03-09T00:00:00+00:00")
    assert read_whole({}, {"orders": again}) and read_whole({"orders": earlier}, {"orders": again})
    assert not read_whole({"orders": earlier}, {"orders": moved})  # its changes only
    assert not read_whole({}, {"orders": again, "plans": part})  # one stopped by the row guard
    assert not read_whole(
        {"plans": part}, {"plans": again.__class__(whole_at=part.whole_at)}
    )  # its last part


# ------------------------------------------------------------------------------------------------------- the worker's


@dataclass
class Rig:
    control: Any
    s3: Any
    db: Database
    settings: Any
    workdir: Path

    def acts(self, *, guarded: bool = False, **settings: Any) -> SyncActivities:
        s = self.settings.model_copy(update=settings)
        return SyncActivities(
            s,
            self.db,
            Vault(build_key_service(s)),
            self.s3,
            ConfigRegistry(self.db, s, lambda: None, values_only=True),
            ConnectorRegistry({}, {"lite": Lite, "postgres": Postgres}),
            MemoryPublisher(),
            self.workdir,
            reach=None if guarded else lambda shipped: nearby,
            heartbeat_s=0.05,
        )


@pytest.fixture
async def rig(control: Any, cluster: Any, s3_client: Any, tmp_path: Path) -> AsyncIterator[Rig]:
    url = cluster.control("dcs_control_acquire")
    settings = control.settings.model_copy(update={"control_db_url": SecretStr(url)})
    db = Database(url, pool_size=2)
    (work := tmp_path / "work").mkdir()
    yield Rig(control, s3_client, db, settings, work)
    await db.dispose()


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    build(tmp_path / "shop.db")
    return tmp_path / "shop.db"


@dataclass(frozen=True)
class DbSource:
    org: dict[str, Any]
    id: str

    @property
    def tenant(self) -> str:
        return str(self.org["tenant_id"])

    @property
    def workflow_id(self) -> str:
        return sync_workflow_id(self.tenant, self.id)

    def sync(self, run_id: str, full_refresh: tuple[str, ...] = ()) -> SyncSourceInput:
        return SyncSourceInput(self.org["id"], self.tenant, self.id, run_id, list(full_refresh))

    @property
    def look(self) -> DiscoverSourceInput:
        return DiscoverSourceInput(self.org["id"], self.tenant, self.id)


def lite_config(shop: Path, *tables: dict[str, Any]) -> dict[str, Any]:
    return {"auth_type": "api_key", "settings": {"path": str(shop)}, "tables": list(tables)}


async def database_source(
    control: Any,
    org: dict[str, Any],
    config: dict[str, Any],
    *,
    catalog: str = "lite",
    channel: str = "database",
    fields: dict[str, str] | None = None,
) -> DbSource:
    source_id, org_id = uuid.uuid4(), uuid.UUID(org["id"])
    async with control.state.db.platform_tx() as s:
        await s.execute(
            insert(Source).values(
                id=source_id,
                org_id=org_id,
                catalog_id=catalog,
                channel=channel,
                name=f"Database {source_id.hex[:8]}",
                config=config,
                status="active",
            )
        )
        key = await s.get(TenantKey, org_id)
    tkey = VaultTenantKey(org["tenant_id"], key.kms_key_arn, bytes(key.wrapped_dek))
    aad = build_aad(org["tenant_id"], "source_auth", str(source_id))
    through = (config.get("ssh") or {}).get("host")
    spec = Postgres(nearby).spec()
    sealed_for = credential_hosts(spec, config["settings"], through) if catalog == "postgres" else None
    held = (fields or {"key": KEY}) | ({CREDENTIAL_HOSTS: sealed_for} if sealed_for else {})
    plaintext = json.dumps(held).encode()
    sealed = await Vault(build_key_service(control.settings)).seal(tkey, plaintext, aad)
    async with control.state.db.platform_tx() as s:
        await s.execute(
            insert(Credential).values(
                org_id=org_id,
                source_id=source_id,
                kind="source_auth",
                ciphertext=sealed.ciphertext,
                nonce=sealed.nonce,
                aad=sealed.aad,
            )
        )
    return DbSource(org, str(source_id))


async def queued(control: Any, src: DbSource) -> str:
    run_id = uuid.uuid4()
    async with control.state.db.platform_tx() as s:
        await s.execute(
            insert(SyncRun).values(
                id=run_id,
                org_id=uuid.UUID(src.org["id"]),
                source_id=uuid.UUID(src.id),
                trigger="manual",
                status="queued",
                stats={},
            )
        )
    return str(run_id)


async def states(control: Any, src: DbSource) -> dict[str, dict[str, Any]]:
    async with control.state.db.platform_tx() as s:
        rows = (await s.execute(select(SyncState).where(SyncState.source_id == uuid.UUID(src.id)))).scalars()
        return {r.stream: r.cursor for r in rows}


async def discovery_of(control: Any, src: DbSource) -> Any:
    async with control.state.db.platform_tx() as s:
        return await s.get(SourceDiscovery, uuid.UUID(src.id))


def env(src: DbSource) -> ActivityEnvironment:
    e = ActivityEnvironment()
    e.info = dataclasses.replace(e.info, workflow_id=src.workflow_id, attempt=1)
    return e


def manifest_of(s3: Any, key: str | None) -> Any:
    assert key is not None
    return json.loads(s3.get_object(Bucket=BUCKET, Key=key)["Body"].read())


async def synced(
    rig: Rig, control: Any, src: DbSource, acts: SyncActivities, full_refresh: tuple[str, ...] = ()
) -> ExtractResult:
    """One sync, begun, extracted, registered and committed; its extract's result."""
    sync = src.sync(await queued(control, src), full_refresh)
    begun = await env(src).run(acts.begin, sync)
    assert begun.go and not begun.oauth
    result: ExtractResult = await env(src).run(acts.extract, ExtractInput(sync, src.workflow_id))
    if result.manifest_key is not None:
        registry = RegistryActivities(
            control.settings, rig.s3, control.state.workflows.activities.role_password
        )
        await registry.register_batch(RegisterBatchInput(src.org["id"], src.tenant, result.manifest_key))
        committed = await env(src).run(acts.commit, CommitInput(sync, result.manifest_key))
        assert isinstance(committed, CommitResult) and committed.streams > 0
    return result


def outcomes(result: ExtractResult) -> dict[str, tuple[str, int]]:
    return {o.stream: (o.status, o.records) for o in result.streams}


async def refused_with(coro: Any, match: str) -> None:
    with pytest.raises(ApplicationError, match=match) as err:
        await coro
    assert err.value.type == SYNC_REFUSED and err.value.non_retryable


@pytest.mark.integration
async def test_a_databases_chosen_tables_sync_whole_and_then_by_their_changes(
    rig: Rig, control: Any, s3_client: Any, shop: Path
) -> None:
    _, org = await control.signup("Tables Co", "IN")
    tables = ({"stream": "orders", "cursor": "updated_at"}, {"stream": "audit_log"}, {"stream": "customers"})
    src = await database_source(control, org, lite_config(shop, *tables))
    acts = rig.acts()

    first = await synced(rig, control, src, acts)
    assert first.check is None
    assert outcomes(first) == {"orders": ("read", 7), "audit_log": ("read", 5), "customers": ("read", 1)}
    doc = manifest_of(s3_client, first.manifest_key)
    assert (doc["channel"], doc["connector"]["id"], doc["window"]["mode"]) == ("DATABASE", "lite", "full")
    by_stream = {s["stream"]: s for s in doc["streams"]}
    assert (by_stream["orders"]["primary_key"], by_stream["orders"]["cursor_field"]) == (["id"], "updated_at")
    assert (by_stream["customers"]["primary_key"], by_stream["audit_log"]["primary_key"]) == (["code"], [])
    kept = await states(control, src)
    assert sorted(kept) == ["audit_log", "customers", "orders"]
    assert kept["orders"]["cursor"] == "2026-03-02T16:00:00" and kept["orders"]["key"] == ["id"]

    later = T0 + timedelta(days=2)
    change(shop, update(ORDERS).where(ORDERS.c.id == 3).values(amount=999, updated_at=later))
    second = await synced(rig, control, src, acts)
    # what changed, and the row at the cursor again: a snapshot's end keeps no keys of its last rows
    assert outcomes(second)["orders"] == ("read", 2) and outcomes(second)["audit_log"] == ("read", 5)
    doc = manifest_of(s3_client, second.manifest_key)
    assert doc["window"]["mode"] == "incremental"
    assert (await states(control, src))["orders"]["cursor"] == later.isoformat()

    third = await synced(rig, control, src, acts, ("orders",))
    assert outcomes(third)["orders"] == ("read", 7)
    assert manifest_of(s3_client, third.manifest_key)["window"]["mode"] == "full"


@pytest.mark.integration
async def test_a_batch_names_the_foreign_keys_between_its_owners_tables(
    rig: Rig, control: Any, shop: Path
) -> None:
    """ADR-0193: from what the last look found, which only a look at the database it is now can say."""
    _, org = await control.signup("Linked Co", "IN")
    lines = {"stream": "order_lines", "cursor": "modified"}
    config = lite_config(shop, lines, {"stream": "orders", "cursor": "updated_at"})
    src = await database_source(control, org, config)
    acts = rig.acts()

    async def links(*full_refresh: str) -> tuple[str, dict[str, Any]]:
        doc = manifest_of(rig.s3, (await synced(rig, control, src, acts, full_refresh)).manifest_key)
        return doc["manifest_version"], {s["stream"]: s.get("foreign_keys") for s in doc["streams"]}

    assert await links() == ("1.0", {"order_lines": None, "orders": None})  # nobody has looked
    looked = await env(src).run(DiscoveryActivities(acts).discover_source, src.look)
    assert looked.ok
    named = [{"columns": ["order_id"], "stream": "orders", "referred_columns": ["id"]}]
    assert await links("order_lines", "orders") == ("2.0", {"order_lines": named, "orders": None})

    async def configured(config: dict[str, Any]) -> None:
        async with control.state.db.platform_tx() as s:
            await s.execute(update(Source).where(Source.id == uuid.UUID(src.id)).values(config=config))

    await configured(lite_config(shop, lines))  # the orders are not read: there is nothing to refer to
    assert await links("order_lines") == ("1.0", {"order_lines": None})
    await configured(config | {"settings_at": datetime.now(UTC).isoformat()})  # another database, maybe
    assert (await links())[0] == "1.0"
    await configured(config)
    async with acts.db.org_tx(uuid.UUID(org["id"]), None) as s:  # control-api may not write one
        row = await s.get(SourceDiscovery, uuid.UUID(src.id))
        row.ciphertext = row.ciphertext[:-1] + bytes([row.ciphertext[-1] ^ 1])
    assert (await links("orders"))[0] == "1.0"  # what cannot be read stops no sync


@pytest.mark.integration
async def test_changed_settings_read_every_table_whole_again(rig: Rig, control: Any, shop: Path) -> None:
    """The settings may name another database now: a cursor kept before they changed is not one of its values."""
    _, org = await control.signup("Moved Co", "IN")
    config = lite_config(shop, {"stream": "orders", "cursor": "updated_at"})
    src = await database_source(control, org, config)
    acts = rig.acts()
    await synced(rig, control, src, acts)
    assert outcomes(await synced(rig, control, src, acts))["orders"][1] < 7  # from its cursor

    async with control.state.db.platform_tx() as s:  # as control-api leaves the source
        moved = config | {"settings_at": datetime.now(UTC).isoformat()}
        await s.execute(update(Source).where(Source.id == uuid.UUID(src.id)).values(config=moved))
    again = await synced(rig, control, src, acts)
    assert outcomes(again)["orders"] == ("read", 7)
    assert manifest_of(rig.s3, again.manifest_key)["window"]["mode"] == "full"
    assert (
        outcomes(await synced(rig, control, src, acts))["orders"][1] < 7
    )  # and from its new cursor after that


@pytest.mark.integration
async def test_a_table_with_nothing_left_to_read_keeps_its_state_without_a_batch(
    rig: Rig, control: Any, shop: Path
) -> None:
    """A snapshot the row guard stopped at the table's last rows ends at the next sync though it lands nothing;
    otherwise the table would stay in its snapshot and its changes never be read."""
    _, org = await control.signup("Guarded Co", "IN")
    src = await database_source(control, org, lite_config(shop, {"stream": "orders", "cursor": "updated_at"}))
    acts = rig.acts()
    limits = Limits(page_rows=7, max_rows=7)

    async def seven(config: Any) -> Limits:
        return limits

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("acquire_worker.activities.panel_limits", seven)
        first = await synced(rig, control, src, acts)
        assert outcomes(first)["orders"] == ("read", 7)
        kept = (await states(control, src))["orders"]
        assert (kept["mode"], kept["position"]) == ("snapshot", [7])
        second = await synced(rig, control, src, acts)
    assert second.manifest_key is None and outcomes(second)["orders"] == ("empty", 0)
    kept = (await states(control, src))["orders"]
    assert (kept["mode"], kept["position"], kept["cursor"]) == (None, None, "2026-03-02T16:00:00")


@pytest.mark.integration
async def test_a_table_that_cannot_be_read_fails_alone(rig: Rig, control: Any, shop: Path) -> None:
    _, org = await control.signup("Partial Co", "IN")
    tables = ({"stream": "gone"}, {"stream": "orders", "cursor": "note"}, {"stream": "customers"})
    src = await database_source(control, org, lite_config(shop, *tables))
    result = await synced(rig, control, src, rig.acts())
    assert outcomes(result) == {"gone": ("failed", 0), "orders": ("failed", 0), "customers": ("read", 1)}
    assert [o.reason for o in result.streams] == ["not_found", "invalid_settings", None]
    assert sorted(await states(control, src)) == ["customers"]


@pytest.mark.integration
async def test_begin_and_the_checks_refuse_what_a_database_source_lacks(
    rig: Rig, control: Any, shop: Path
) -> None:
    _, org = await control.signup("Bare Co", "IN")
    acts = rig.acts()
    bare = await database_source(control, org, lite_config(shop))
    begun = await env(bare).run(acts.begin, bare.sync(await queued(control, bare)))
    assert begun == BeginResult(False, "failed", "no_tables")
    # an API's connector never drives a database, nor a database's an API
    as_api = await database_source(control, org, lite_config(shop), channel="api")
    begun = await env(as_api).run(acts.begin, as_api.sync(await queued(control, as_api)))
    assert begun == BeginResult(False, "failed", "connector_unknown")
    looks = DiscoveryActivities(acts)
    await refused_with(env(as_api).run(looks.discover_source, as_api.look), "this worker syncs")
    await refused_with(
        env(bare).run(acts.check_source, CheckSourceInput(org["id"], bare.tenant, as_api.id)), "not shipped"
    )


@pytest.mark.integration
async def test_a_database_is_checked_with_its_stored_credential(rig: Rig, control: Any, shop: Path) -> None:
    _, org = await control.signup("Checked Tables Co", "IN")
    acts = rig.acts()

    async def check(config: dict[str, Any]) -> CheckSourceResult:
        src = await database_source(control, org, config)
        inp = CheckSourceInput(org["id"], src.tenant, src.id)
        result: CheckSourceResult = await env(src).run(acts.check_source, inp)
        return result

    assert await check(lite_config(shop)) == CheckSourceResult(True)
    assert await check(lite_config(shop / "nowhere")) == CheckSourceResult(False, "unreachable")
    assert await check({"auth_type": "api_key", "settings": {}}) == CheckSourceResult(
        False, "invalid_settings"
    )


@pytest.mark.integration
async def test_what_a_database_holds_is_kept_sealed_for_its_tenant(
    rig: Rig, control: Any, shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, org = await control.signup("Looked Into Co", "IN")
    src = await database_source(control, org, lite_config(shop))
    acts = rig.acts()
    looks, opening = DiscoveryActivities(acts), acts.open_source
    read: list[datetime] = []

    async def noted(*args: Any) -> Opened:
        read.append(datetime.now(UTC))
        return await opening(*args)

    monkeypatch.setattr(acts, "open_source", noted)
    assert [a.__name__ for a in looks.all()] == ["discover_source", "server_certificate"]
    found = await env(src).run(looks.discover_source, src.look)
    assert found == DiscoverSourceResult(True, None, 6, 0)

    row = await discovery_of(control, src)
    assert row.looked_at <= read[0]  # settings changed after they were read make the look an old one
    assert (row.reason, row.tables, row.left_out, row.found_at) == (None, 6, 0, row.looked_at)
    assert b"orders" not in row.ciphertext and row.aad == build_aad(
        src.tenant, SOURCE_DISCOVERY_PURPOSE, src.id
    )
    async with control.state.db.platform_tx() as s:
        key = await s.get(TenantKey, uuid.UUID(org["id"]))
    tkey = VaultTenantKey(src.tenant, key.kms_key_arn, bytes(key.wrapped_dek))
    vault = Vault(build_key_service(control.settings))
    opened = from_bytes(await vault.open(tkey, Sealed(row.ciphertext, row.nonce, row.aad)))
    assert "orders" in {t.name for t in opened.tables}

    # a look that fails says why, and what was found before stays
    async with control.state.db.platform_tx() as s:
        gone = lite_config(shop / "nowhere")
        await s.execute(update(Source).where(Source.id == uuid.UUID(src.id)).values(config=gone))
    assert await env(src).run(looks.discover_source, src.look) == DiscoverSourceResult(False, "unreachable")
    later = await discovery_of(control, src)
    assert (later.reason, later.tables, later.ciphertext) == ("unreachable", 6, row.ciphertext)
    assert later.found_at == row.found_at and later.looked_at > row.looked_at

    async with control.state.db.platform_tx() as s:
        broken = {"auth_type": "api_key", "settings": {}}
        await s.execute(update(Source).where(Source.id == uuid.UUID(src.id)).values(config=broken))
    assert (await env(src).run(looks.discover_source, src.look)).reason == "invalid_settings"


@pytest.mark.integration
async def test_a_servers_certificate_is_shown_sealed_and_then_trusted(rig: Rig, control: Any) -> None:
    """ADR-0166, the whole way: looked at, pinned, and from then on the only one the driver accepts."""
    _, org = await control.signup("Pinned Co", "IN")
    acts = rig.acts(guarded=True, acquire_private_hosts=["127.0.0.1"])
    server, another = issue("stone-01"), issue("stone-01")
    login = {"user": "dcs_reader", "password": "pw-ReadOnly-90210"}

    def greet(sock: socket.socket) -> bool:
        sock.recv(8)
        sock.sendall(b"S")
        return True

    async def at(port: int, tls: dict[str, Any] | None = None) -> Any:
        config: dict[str, Any] = {
            "auth_type": "basic",
            "settings": {"host": "127.0.0.1", "port": port, "database": "shop"},
        }
        config |= {"tls": tls} if tls else {}
        return await database_source(control, org, config, catalog="postgres", fields=login)

    async def checked(src: Any) -> str | None:
        inp = CheckSourceInput(org["id"], src.tenant, src.id)
        result: CheckSourceResult = await env(src).run(acts.check_source, inp)
        return result.reason

    looks = DiscoveryActivities(acts)
    with tls_server(server, greet) as port:
        # looked at whatever the source trusts now: a certificate that was replaced is why its owner asks
        src = await at(port, {"mode": "pinned", "certificate": another.pem})
        inp = ServerCertificateInput(org["id"], src.tenant, src.id, "req1")
        shown = await env(src).run(looks.server_certificate, inp)
        assert (shown.ok, shown.reason, shown.pins_any) == (True, None, False)
        async with control.state.db.platform_tx() as s:
            key = await s.get(TenantKey, uuid.UUID(org["id"]))
        aad = build_aad(src.tenant, SERVER_CERTIFICATE_PURPOSE, server_certificate_record(src.id, "req1"))
        sealed = Sealed(base64.b64decode(shown.ciphertext), base64.b64decode(shown.nonce), aad)
        tkey = VaultTenantKey(src.tenant, key.kms_key_arn, bytes(key.wrapped_dek))
        assert await Vault(build_key_service(control.settings)).open(tkey, sealed) == server.der

        assert await checked(src) == "tls_failed"
        pinned = await at(port, {"mode": "pinned", "certificate": server.pem})
        assert await checked(pinned) == "unreachable"  # TLS was made; the stand-in says no more
    gone = await env(src).run(looks.server_certificate, inp)
    assert gone == ServerCertificateResult(False, "unreachable")
    refused = DiscoveryActivities(rig.acts(guarded=True))
    assert (await env(src).run(refused.server_certificate, inp)).reason == "blocked_address"


@pytest.mark.integration
async def test_a_look_refused_on_the_way_says_why(rig: Rig, control: Any, shop: Path) -> None:
    _, org = await control.signup("Private Co", "IN")
    src = await database_source(control, org, lite_config(shop))

    @contextmanager
    def refusing(cfg: ResolvedConfig) -> Iterator[Target]:
        raise ConnectorError("blocked_address")
        yield Target("", "", 0)

    acts = dataclasses.replace(rig.acts(), reach=lambda shipped: refusing)
    looked = await env(src).run(DiscoveryActivities(acts).discover_source, src.look)
    assert looked == DiscoverSourceResult(False, "blocked_address")
    row = await discovery_of(control, src)
    assert (row.reason, row.found_at, row.ciphertext) == ("blocked_address", None, None)


@pytest.mark.integration
async def test_a_look_stays_in_the_organisation_it_was_given(rig: Rig, control: Any, shop: Path) -> None:
    _, mine = await control.signup("Mine Tables Co", "IN")
    _, theirs = await control.signup("Their Tables Co", "IN")
    src = await database_source(control, theirs, lite_config(shop))
    looks = DiscoveryActivities(rig.acts())
    as_mine = DiscoverSourceInput(mine["id"], mine["tenant_id"], src.id)
    await refused_with(env(src).run(looks.discover_source, as_mine), "not this organisation's")
    mixed = DiscoverSourceInput(theirs["id"], mine["tenant_id"], src.id)
    await refused_with(env(src).run(looks.discover_source, mixed), "do not match")
    await env(src).run(looks.discover_source, src.look)
    async with rig.db.org_tx(uuid.UUID(mine["id"]), None) as s:  # RLS: another organisation's is not there
        assert (await s.execute(select(SourceDiscovery))).first() is None
        with pytest.raises(Exception, match="permission denied"):  # and this login deletes none
            await s.execute(delete(SourceDiscovery))


@pytest.mark.integration
async def test_the_panel_sets_the_limits_tables_are_read_by(rig: Rig, control: Any) -> None:
    acts = rig.acts()
    assert await panel_limits(acts.config) == Limits()  # the panel's defaults are the connector's
    actor = Actor.system("test")
    await control.state.config.set("wheels.db_page_rows", 2_000, actor=actor)
    await control.state.config.set("wheels.db_max_value_kib", 4, actor=actor)
    try:
        read = await panel_limits(rig.acts().config)
        assert (read.page_rows, read.max_value_bytes) == (2_000, 4_096)
    finally:
        await control.state.config.reset("wheels.db_page_rows", actor=actor)
        await control.state.config.reset("wheels.db_max_value_kib", actor=actor)


# ------------------------------------------------------------------------------------------------------ a real server
@pytest.fixture(scope="module")
def postgres(pg_container: Any) -> Iterator[dict[str, Any]]:
    """An owner's database with the read-only user the snippet makes."""
    host, port = pg_container.get_container_host_ip(), int(pg_container.get_exposed_port(5432))
    name, password = f"client_{uuid.uuid4().hex[:8]}", secrets.token_urlsafe(12)
    admin = {"host": host, "port": port, "user": "postgres", "password": pg_container.password}
    with psycopg.connect(**admin, dbname="postgres", autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")
        conn.execute(f"CREATE ROLE {name} LOGIN PASSWORD '{password}'")
    with psycopg.connect(**admin, dbname=name, autocommit=True) as conn:
        conn.execute(
            "CREATE TABLE members (id bigint PRIMARY KEY, name text, fee numeric(12, 2), updated_at timestamptz);"
            "INSERT INTO members SELECT g, 'm' || g, g * 100.5, "
            "timestamptz '2026-03-01 00:00:00+00' + g * interval '1 hour' FROM generate_series(1, 30) g;"
            f"GRANT SELECT ON members TO {name}"
        )
    yield {"host": host, "port": port, "database": name, "user": name, "password": password}
    with psycopg.connect(**admin, dbname="postgres", autocommit=True) as conn:
        conn.execute(f"DROP DATABASE {name} WITH (FORCE)")
        conn.execute(f"DROP ROLE {name}")


@pytest.mark.integration
async def test_a_postgres_database_is_checked_looked_into_and_synced_behind_the_guard(
    rig: Rig, control: Any, s3_client: Any, postgres: dict[str, Any]
) -> None:
    _, org = await control.signup("Postgres Co", "IN")
    config = {
        "auth_type": "basic",
        "settings": {k: postgres[k] for k in ("host", "port", "database")},
        "tables": [{"stream": "members", "cursor": "updated_at"}],
    }
    login = {k: postgres[k] for k in ("user", "password")}
    src = await database_source(control, org, config, catalog="postgres", fields=login)
    inp = CheckSourceInput(org["id"], src.tenant, src.id)

    refused = await env(src).run(rig.acts(guarded=True).check_source, inp)
    assert refused == CheckSourceResult(
        False, "blocked_address"
    )  # a private address the deployment did not name

    acts = rig.acts(guarded=True, acquire_private_hosts=[postgres["host"]])
    assert await env(src).run(acts.check_source, inp) == CheckSourceResult(True)
    looked = await env(src).run(DiscoveryActivities(acts).discover_source, src.look)
    assert looked == DiscoverSourceResult(True, None, 1, 0)

    result = await synced(rig, control, src, acts)
    assert outcomes(result) == {"members": ("read", 30)}
    doc = manifest_of(s3_client, result.manifest_key)
    assert doc["connector"] == {"id": "postgres", "version": "1.0.0"}
    (members,) = doc["streams"]
    assert (members["primary_key"], members["cursor_field"], members["row_count"]) == (
        ["id"],
        "updated_at",
        30,
    )
    assert (await states(control, src))["members"]["cursor"] == "2026-03-02T06:00:00+00:00"
    again = await synced(rig, control, src, acts)
    assert outcomes(again) == {"members": ("read", 1)}  # the row at the cursor, once more

    wrong = await database_source(
        control, org, config, catalog="postgres", fields={**login, "password": "not-it"}
    )
    checked = await env(wrong).run(acts.check_source, CheckSourceInput(org["id"], wrong.tenant, wrong.id))
    assert checked == CheckSourceResult(False, "unauthorized")

    # the source names another host and nobody typed the password again: it goes nowhere (ADR-0166)
    elsewhere = config | {"settings": config["settings"] | {"host": "127.0.0.2"}}
    async with control.state.db.platform_tx() as s:
        await s.execute(update(Source).where(Source.id == uuid.UUID(src.id)).values(config=elsewhere))
    away = rig.acts(guarded=True, acquire_private_hosts=[postgres["host"], "127.0.0.2"])
    await refused_with(env(src).run(away.check_source, inp), "given for another host")
    await refused_with(synced(rig, control, src, away), "given for another host")


@pytest.mark.integration
async def test_a_postgres_database_is_read_through_its_owners_ssh_server(
    rig: Rig, control: Any, s3_client: Any, postgres: dict[str, Any]
) -> None:
    """ADR-0175, from the host key it shows to the rows it leads to, with the key and the line DCS made."""
    _, org = await control.signup("Behind A Gate Co", "IN")
    name, port = "db.shop.internal", 5432  # as the SSH server knows it: nobody else can resolve it
    config = {
        "auth_type": "basic",
        "settings": {"host": name, "port": port, "database": postgres["database"]},
        "tables": [{"stream": "members", "cursor": "updated_at"}],
        "ssh": {"host": "127.0.0.1", "port": 1, "user": "dcs"},
    }
    login = {k: postgres[k] for k in ("user", "password")}
    src = await database_source(control, org, config, catalog="postgres", fields=login)
    inp = CheckSourceInput(org["id"], src.tenant, src.id)
    acts = rig.acts(guarded=True, acquire_private_hosts=["127.0.0.1"])
    looks = DiscoveryActivities(acts)
    pairs = CredentialActivities(rig.settings, rig.db, acts.vault, acts.connectors, None)
    await refused_with(env(src).run(acts.check_source, inp), "no credential")  # without DCS's key
    made = await env(src).run(
        pairs.make_key_pair, MakeKeyPairInput(org["id"], src.tenant, src.id, SSH_KEY_KIND)
    )
    line = authorized_key("postgres", config["settings"], made.public_key)
    assert line is not None

    async def through(gate: Bastion, host_key: str | None) -> None:
        ssh = {"host": "127.0.0.1", "port": gate.port, "user": "dcs", "host_key": host_key}
        async with control.state.db.platform_tx() as s:
            values = {"config": config | {"ssh": ssh}}
            await s.execute(update(Source).where(Source.id == uuid.UUID(src.id)).values(**values))

    with bastion(line, {(name, port): postgres["port"]}) as gate:
        await through(gate, None)
        assert (await env(src).run(acts.check_source, inp)).reason == "ssh_host_key_unconfirmed"
        seen = await env(src).run(
            looks.server_certificate, ServerCertificateInput(org["id"], src.tenant, src.id, "req1", "ssh")
        )
        async with control.state.db.platform_tx() as s:
            key = await s.get(TenantKey, uuid.UUID(org["id"]))
        aad = build_aad(src.tenant, SERVER_CERTIFICATE_PURPOSE, server_certificate_record(src.id, "req1"))
        sealed = Sealed(base64.b64decode(seen.ciphertext), base64.b64decode(seen.nonce), aad)
        tkey = VaultTenantKey(src.tenant, key.kms_key_arn, bytes(key.wrapped_dek))
        shown = (await Vault(build_key_service(control.settings)).open(tkey, sealed)).decode()
        assert shown == line_of(gate.host_keys[0]) and gate.signed_in == 0  # looked at, not signed in to

        await through(gate, shown)
        assert await env(src).run(acts.check_source, inp) == CheckSourceResult(True)
        looked = await env(src).run(looks.discover_source, src.look)
        assert looked == DiscoverSourceResult(True, None, 1, 0)
        result = await synced(rig, control, src, acts)
        assert outcomes(result) == {"members": ("read", 30)}
        (members,) = manifest_of(s3_client, result.manifest_key)["streams"]
        assert members["row_count"] == 30
        assert set(gate.asked) == {(name, port)} and set(gate.users) == {"dcs"}

        await through(gate, line_of(new_host_key()))  # the server is not the one its owner confirmed
        before = gate.signed_in
        assert (await env(src).run(acts.check_source, inp)).reason == "ssh_host_key_changed"
        assert (await synced(rig, control, src, acts)).check == "ssh_host_key_changed"
        assert gate.signed_in == before
    outside = rig.acts(guarded=True)
    assert (await env(src).run(outside.check_source, inp)).reason == "blocked_address"


def test_the_port_the_line_names_is_the_one_the_connector_would_use() -> None:
    """A spec that lets its owner leave the port out says so here too (``control_api.ssh``)."""
    unnamed = {
        name: shipped.cls.DEFAULT_PORT
        for name in ("postgres", "mysql", "mariadb", "mongodb", "bigquery", "snowflake")
        if (shipped := load_connectors().database(name)) is not None
        and takes_ssh(shipped.spec)
        and "port" not in shipped.spec["config_schema"].get("required", [])
    }
    assert unnamed == USUAL_PORTS
