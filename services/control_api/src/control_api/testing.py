"""Test toolkit shared by control-api, data-api and the isolation suite. Never imported by production code."""

from __future__ import annotations

import asyncio
import os
import secrets
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from temporalio.client import Schedule, ScheduleAlreadyRunningError, ScheduleUpdate
from temporalio.service import RPCError, RPCStatusCode

from control_api.bootstrap import (
    CONTROL_DB,
    ENGINE_RUNS_ROLE,
    ROLES,
    ensure_engine_runs_role,
    ensure_roles_and_db,
    load_catalog,
    migrate,
)
from control_api.cosign_testing import TEST_KEY, public_der
from control_api.db import Database
from control_api.infra.keycloak import NoopIdpAdmin
from control_api.infra.objectstore import ObjectStoreConfig, TenantObjectStore
from control_api.mailer import MemoryMailer
from control_api.realtime import MemoryPublisher
from control_api.settings import ControlSettings
from control_api.state import AppState, WorkflowRunningError, WorkflowUnavailableError
from control_api.workflows.activities import ProvisioningActivities
from control_api.workflows.definitions import DEPROVISION_STEPS, PROVISION_STEPS
from control_api.workflows.inputs import (
    AUDIT_VERIFY_WORKFLOW,
    DEPROVISION_WORKFLOW,
    PROVISION_WORKFLOW,
    FailureInput,
)
from dcs_common.auth import IssuerConfig, JwksCache, TokenValidator, static_jwks_fetcher
from dcs_vault import LocalKeyService, Vault
from dcs_vault.transit import new_key_pair

CUSTOMER_ISSUER = "http://kc.test/realms/dcs"
STAFF_ISSUER = "http://kc.test/realms/dcs-staff"
TUS_HOOK_SECRET = "test-hook-secret-0123456789abcdef"  # noqa: S105 - test-only value
MAIL_HOOK_SECRET = "test-mail-secret-0123456789abcdef"  # noqa: S105 - test-only value
SFTP_HOOK_SECRET = "test-sftp-secret-0123456789abcdef"  # noqa: S105 - test-only value
OAUTH_STATE_SECRET = "test-oauth-state-0123456789abcdef"  # noqa: S105 - test-only value (ADR-0122)
BRIDGE_PAIRING_KEY = "test-bridge-pairing-0123456789ab"  # test-only value (ADR-0158)
# What the Bridge Agent's releases are signed with in tests (ADR-0169); ``signed_release`` signs with it.
BRIDGE_RELEASE_KEY = ec.generate_private_key(ec.SECP256R1())
BRIDGE_UPDATE_KEYS = f"test={public_der(BRIDGE_RELEASE_KEY)}"
# The acquire worker's transit pair (ADR-0118): control-api seals to the public half, the worker opens with the other.
TRANSIT_PRIVATE, TRANSIT_PUBLIC = new_key_pair()


class TokenFactory:
    def __init__(self) -> None:
        self._key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = jwt.algorithms.RSAAlgorithm.to_jwk(self._key.public_key(), as_dict=True)
        jwk.update({"kid": "test", "use": "sig", "alg": "RS256"})
        self.jwks = {"keys": [jwk]}

    def validator(self) -> TokenValidator:
        return TokenValidator(
            [
                IssuerConfig("customer", CUSTOMER_ISSUER, "dcs-api", "jwks://customer"),
                IssuerConfig("staff", STAFF_ISSUER, "dcs-admin-api", "jwks://staff"),
            ],
            JwksCache(static_jwks_fetcher(self.jwks)),
        )

    def customer(
        self, sub: str, email: str, *, mfa: bool = False, verified: bool = True, name: str | None = None
    ) -> str:
        return self._issue(
            CUSTOMER_ISSUER,
            "dcs-api",
            sub,
            email=email,
            email_verified=verified,
            name=name or email.split("@")[0],
            acr="mfa" if mfa else "1",
        )

    def staff(self, sub: str, roles: list[str], *, mfa: bool = True) -> str:
        return self._issue(
            STAFF_ISSUER,
            "dcs-admin-api",
            sub,
            email=f"{sub}@dcs.example",
            realm_access={"roles": roles},
            acr="mfa" if mfa else "1",
        )

    def _issue(self, iss: str, aud: str, sub: str, **claims: Any) -> str:
        now = int(time.time())
        body = {"iss": iss, "aud": aud, "sub": sub, "iat": now, "exp": now + 600, **claims}
        return jwt.encode(body, self._key, algorithm="RS256", headers={"kid": "test"})


@dataclass(frozen=True)
class ClusterUrls:
    admin_url: str  # postgresql://postgres:pw@host:port/postgres
    host: str
    port: int
    passwords: dict[str, str]

    def control(self, role: str, driver: str = "asyncpg") -> str:
        return f"postgresql+{driver}://{role}:{self.passwords[role]}@{self.host}:{self.port}/{CONTROL_DB}"

    def engine_runs(self) -> str:
        """The tool runner's ``dcs_engine_runs`` login, on the ``postgres`` database (ADR-0087)."""
        return f"postgresql://{ENGINE_RUNS_ROLE}:{self.passwords[ENGINE_RUNS_ROLE]}@{self.host}:{self.port}/postgres"


async def bootstrap_cluster(
    admin_url: str, host: str, port: int, *, catalog: Path | None = None
) -> ClusterUrls:
    """The cluster as a deploy leaves it; with ``catalog``, its connector catalog loaded too (ADR-0128)."""
    passwords = {r: secrets.token_urlsafe(16) for r in (*ROLES, ENGINE_RUNS_ROLE)}
    await ensure_roles_and_db(admin_url, passwords)
    await ensure_engine_runs_role(admin_url, passwords[ENGINE_RUNS_ROLE])
    await asyncio.to_thread(migrate, admin_url, passwords["dcs_control_owner"])
    if catalog is not None:
        await load_catalog(admin_url, passwords["dcs_control_owner"], catalog)
    return ClusterUrls(admin_url, host, port, passwords)


def make_settings(urls: ClusterUrls, key_dir: Path, **overrides: Any) -> ControlSettings:
    master = os.urandom(32)
    import base64

    values: dict[str, Any] = {
        "env": "ci",
        "control_db_url": urls.control("dcs_control_app"),
        "tenant_admin_url": urls.admin_url,
        "tenant_db_host": urls.host,
        "tenant_db_port": urls.port,
        "oidc_issuer": CUSTOMER_ISSUER,
        "staff_oidc_issuer": STAFF_ISSUER,
        "key_service": "local",
        "local_master_key": base64.b64encode(master).decode(),
        "local_key_dir": str(key_dir),
        "s3_bucket": "dcs-test",
        "s3_endpoint": None,
        "web_base_url": "http://web.test",
        "tus_public_url": "http://tus.test/v1/tus/",
        "tus_hook_secret": TUS_HOOK_SECRET,
        "mail_hook_secret": MAIL_HOOK_SECRET,
        "sftp_hook_secret": SFTP_HOOK_SECRET,
        "tool_signing_key": public_der(TEST_KEY),  # oci_testing.FakeRegistry signs with it (ADR-0110)
        "acquire_transit_public_key": TRANSIT_PUBLIC,
        "acquire_transit_private_key": TRANSIT_PRIVATE,
        "oauth_state_secret": OAUTH_STATE_SECRET,
        "bridge_pairing_key": BRIDGE_PAIRING_KEY,
        "bridge_update_keys": BRIDGE_UPDATE_KEYS,
    }
    values.update(overrides)
    return ControlSettings(**values)


@dataclass
class InlineWorkflows:
    """Stands in for Temporal: runs the workflow's activities in-process, in the same order as the definitions."""

    activities: ProvisioningActivities | None = None
    started: list[tuple[str, Any, str, str | None]] = field(
        default_factory=list
    )  # (workflow, arg, id, queue)
    run_inline: bool = True
    # Workflows the API waits for (``execute``): what each answers, by name; a missing one is unavailable.
    handlers: dict[str, Callable[[Any], Awaitable[Any]]] = field(default_factory=dict)
    signalled: list[tuple[str, Any, str, Any]] = field(
        default_factory=list
    )  # (workflow, arg, id, signal's arg)
    # ``start_exclusive``: workflow IDs that are running, and workflows Temporal cannot start just now.
    running: set[str] = field(default_factory=set)
    unavailable: set[str] = field(default_factory=set)

    async def execute(
        self,
        workflow: str,
        arg: object,
        *,
        workflow_id: str,
        task_queue: str,
        result_type: type[Any],
        execution_timeout: timedelta,
    ) -> Any:
        self.started.append((workflow, arg, workflow_id, task_queue))
        handler = self.handlers.get(workflow)
        if handler is None:
            raise WorkflowUnavailableError(workflow)
        return await handler(arg)

    async def join(
        self,
        workflow: str,
        arg: object,
        *,
        workflow_id: str,
        task_queue: str,
        result_type: type[Any],
        wait: timedelta,
        execution_timeout: timedelta,
    ) -> Any:
        """As ``execute``; a handler that answers None stands for a workflow that still runs."""
        return await self.execute(
            workflow,
            arg,
            workflow_id=workflow_id,
            task_queue=task_queue,
            result_type=result_type,
            execution_timeout=execution_timeout,
        )

    async def start_exclusive(self, workflow: str, arg: object, *, workflow_id: str, task_queue: str) -> str:
        if workflow in self.unavailable:
            raise WorkflowUnavailableError(workflow)
        if workflow_id in self.running:
            raise WorkflowRunningError(workflow_id)
        self.started.append((workflow, arg, workflow_id, task_queue))
        return workflow_id

    async def signal_with_start(
        self,
        workflow: str,
        arg: object,
        *,
        workflow_id: str,
        signal: str,
        signal_arg: object,
        task_queue: str | None = None,
    ) -> str:
        """Records the request with its signal's argument; ``handlers`` may run it (an assessment in a test).
        A workflow in ``unavailable`` cannot be reached."""
        if workflow in self.unavailable:
            raise WorkflowUnavailableError(workflow)
        self.signalled.append((workflow, arg, workflow_id, signal_arg))
        handler = self.handlers.get(workflow)
        if handler is not None:
            await handler(arg)
        return workflow_id

    async def start(
        self,
        workflow: str,
        arg: object,
        *,
        workflow_id: str,
        allow_retry_failed: bool = False,
        task_queue: str | None = None,
    ) -> str:
        self.started.append((workflow, arg, workflow_id, task_queue))
        if not self.run_inline or self.activities is None:
            return workflow_id
        acts = self.activities
        by_name = {getattr(fn, "__temporal_activity_definition").name: fn for fn in acts.all()}
        if workflow == PROVISION_WORKFLOW:
            try:
                for name, _ in PROVISION_STEPS:
                    await by_name[name](arg)
            except Exception as exc:
                await acts.mark_failed(FailureInput(arg.org_id, arg.tenant_id, str(exc)))  # type: ignore[attr-defined]
                raise
        elif workflow == DEPROVISION_WORKFLOW:
            for name, _ in DEPROVISION_STEPS:
                await by_name[name](arg)
        elif workflow == AUDIT_VERIFY_WORKFLOW:
            await acts.verify_all_chains()
        return workflow_id


def build_test_state(settings: ControlSettings, tokens: TokenFactory, store: TenantObjectStore) -> AppState:
    import base64

    db = Database(settings.control_db_url.get_secret_value(), pool_size=5)
    publisher = MemoryPublisher()
    mailer = MemoryMailer()
    vault = Vault(
        LocalKeyService(
            base64.b64decode(settings.local_master_key.get_secret_value()), Path(settings.local_key_dir)
        )
    )
    acts = ProvisioningActivities(
        settings=settings,
        db=Database(settings.control_db_url.get_secret_value(), pool_size=3),
        vault=vault,
        store=store,
        idp=NoopIdpAdmin(),
        publisher=publisher,
        mailer=mailer,
    )
    state = AppState(
        settings=settings,
        db=db,
        validator=tokens.validator(),
        workflows=InlineWorkflows(acts),  # type: ignore[arg-type]
        publisher=publisher,
        mailer=mailer,
        vault=vault,
        s3=store.client,
    )
    acts.config = state.config  # the worker reads the same panel values as the API
    return state


def new_store(client: Any, bucket: str) -> TenantObjectStore:
    return TenantObjectStore(client, ObjectStoreConfig(bucket))


def signed_release(
    version: str,
    replaces_from: str = "1.0.0",
    *,
    machines: tuple[tuple[str, str], ...] = (("windows", "amd64"), ("linux", "amd64")),
    installers: tuple[str, ...] = (),
    key: ec.EllipticCurvePrivateKey = BRIDGE_RELEASE_KEY,
    key_id: str = "test",
) -> dict[str, str]:
    """A release of the Bridge Agent as ``scripts/bridge_release.py`` hands it over; its files exist nowhere.
    ``installers``: kinds of them (``msi``, ``deb``, ``rpm``), each for amd64."""
    import base64
    import hashlib

    from cryptography.hazmat.primitives import hashes

    from dcs_contracts.bridge.v1 import bridge_pb2 as pb

    made = pb.ReleaseManifest(version=version, replaces_from=replaces_from)
    made.released_at.FromJsonString("2026-12-24T10:00:00Z")
    for os_, architecture in machines:
        made.files.add(
            os=pb.OperatingSystem.Value(f"OPERATING_SYSTEM_{os_.upper()}"),
            architecture=pb.Architecture.Value(f"ARCHITECTURE_{architecture.upper()}"),
            sha256=hashlib.sha256(f"{version} {os_} {architecture}".encode()).digest(),
            size_bytes=12 << 20,
        )
    for kind in installers:
        name = f"DCS-Bridge-{version}-x64.{kind}"
        made.installers.add(
            os=pb.OPERATING_SYSTEM_WINDOWS if kind == "msi" else pb.OPERATING_SYSTEM_LINUX,
            architecture=pb.ARCHITECTURE_AMD64,
            name=name,
            sha256=hashlib.sha256(name.encode()).digest(),
            size_bytes=14 << 20,
        )
    manifest = made.SerializeToString()
    return {
        "manifest": base64.b64encode(manifest).decode(),
        "signature": base64.b64encode(key.sign(manifest, ec.ECDSA(hashes.SHA256()))).decode(),
        "key_id": key_id,
    }


async def seed_agent(cluster: ClusterUrls, org_id: str, **values: Any) -> uuid.UUID:
    """A paired Bridge Agent as the relay writes one, with the relay's own login (ADR-0158)."""
    import json
    from datetime import UTC, datetime

    import asyncpg

    row: dict[str, Any] = {
        "id": uuid.uuid4(),
        "org_id": uuid.UUID(org_id),
        "hostname": "ACCOUNTS-PC",
        "os": "windows",
        "architecture": "amd64",
        "os_version": "Windows 11 Pro (10.0.26100)",
        "version": "1.0.0",
        "cert_fingerprint": secrets.token_bytes(32),
        "cert_not_after": datetime.now(UTC) + timedelta(days=30),
        **values,
    }
    if isinstance(row.get("resources"), list):
        row["resources"] = json.dumps(row["resources"])
    names = ", ".join(row)
    marks = ", ".join(f"${i}" for i in range(1, len(row) + 1))
    conn = await asyncpg.connect(
        cluster.control("dcs_control_bridge").replace("postgresql+asyncpg", "postgresql")
    )
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.org_id', $1, true)", org_id)
            await conn.execute(f"INSERT INTO bridge_agent ({names}) VALUES ({marks})", *row.values())
    finally:
        await conn.close()
    found: uuid.UUID = row["id"]
    return found


async def seed_bridge_job(cluster: ClusterUrls, org_id: str, agent_id: uuid.UUID, **values: Any) -> uuid.UUID:
    """A job for a paired machine as the acquire worker writes one, with that worker's own login (ADR-0160)."""
    from datetime import UTC, datetime

    import asyncpg

    now = datetime.now(UTC)
    row: dict[str, Any] = {
        "id": uuid.uuid4(),
        "org_id": uuid.UUID(org_id),
        "agent_id": agent_id,
        "resource_id": uuid.uuid4(),
        "kind": "list_tally_companies",
        "spec": b"\x52\x00",  # Job.list_tally_companies, empty
        "max_bytes": 1 << 20,
        "send_by": now + timedelta(hours=12),
        "deadline": now + timedelta(hours=36),
        **values,
    }
    names = ", ".join(row)
    marks = ", ".join(f"${i}" for i in range(1, len(row) + 1))
    conn = await asyncpg.connect(
        cluster.control("dcs_control_acquire").replace("postgresql+asyncpg", "postgresql")
    )
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.org_id', $1, true)", org_id)
            await conn.execute(f"INSERT INTO bridge_job ({names}) VALUES ({marks})", *row.values())
    finally:
        await conn.close()
    made: uuid.UUID = row["id"]
    return made


def unique_email(prefix: str = "user") -> str:
    return f"{prefix}.{uuid.uuid4().hex[:10]}@example.test"


# ------------------------------------------------------------------------------------------- datasets (P1-T11b)
@dataclass(frozen=True)
class SeededDataset:
    batch_id: str
    dataset_id: str
    source_id: str
    stream: str
    bronze_uri: str
    rows: int


def bronze_part(
    columns: dict[str, list[str | None]],
    first_row: int,
    *,
    name: str,
    parser: str,
    originals: list[str | None] | None,
    row_group_rows: int,
    locators: list[str] | None = None,
) -> bytes:
    """One Bronze Parquet part the way the parse worker writes it (plan D8): text columns, then the row number and
    the source locator (``line=<n>`` unless ``locators`` are given), plus the writer's metadata."""
    import io
    import json

    import pyarrow as pa
    import pyarrow.parquet as pq

    rows = len(next(iter(columns.values()))) if columns else 0
    arrays: dict[str, Any] = {k: pa.array(v, type=pa.string()) for k, v in columns.items()}
    arrays["__dcs_row_number"] = pa.array(range(first_row, first_row + rows), type=pa.int64())
    arrays["__dcs_source_locator"] = pa.array(
        locators if locators is not None else [f"line={first_row + i + 1}" for i in range(rows)],
        type=pa.string(),
    )
    table = pa.table(arrays).replace_schema_metadata(
        {
            "dcs.bronze_version": "1",
            "dcs.parser": parser,
            "dcs.table": name,
            "dcs.original_columns": json.dumps(originals or [None] * len(columns), ensure_ascii=False),
        }
    )
    sink = io.BytesIO()
    pq.write_table(table, sink, row_group_size=max(1, row_group_rows))
    return sink.getvalue()


async def seed_dataset(
    registry: Any,
    s3: Any,
    org: dict[str, Any],
    columns: dict[str, list[str | None]],
    *,
    name: str = "Members",
    parser: str = "delimited/1",
    originals: list[str | None] | None = None,
    warnings: list[str] | None = None,
    rows_per_part: int = 1_000_000,
    row_group_rows: int = 1_000,
    profile: bool = True,
) -> SeededDataset:
    """Write one dataset's Bronze parts and manifest for ``org``, register the batch and (by default) profile it,
    through ``registry`` (a ``RegistryActivities``) exactly as the control worker does."""
    from dcs_common.tenant import TenantContext
    from dcs_contracts.manifest import manifest_bytes
    from dcs_contracts.workflows import ProfileBatchInput, RegisterBatchInput

    bucket, tenant = registry.settings.s3_bucket, org["tenant_id"]
    batch, source, stream = (
        str(uuid.uuid4()),
        str(uuid.uuid4()),
        "t001_" + (name.lower().replace(" ", "_") or "table"),
    )
    zone = f"tenants/{tenant}/bronze/"
    prefix = f"{zone}{source}/{stream}/batch={batch}/"
    total = len(next(iter(columns.values()))) if columns else 0
    starts = range(0, max(total, 1), max(1, rows_per_part))
    for index, start in enumerate(starts):
        chunk = {k: v[start : start + rows_per_part] for k, v in columns.items()}
        body = bronze_part(
            chunk, start + 1, name=name, parser=parser, originals=originals, row_group_rows=row_group_rows
        )
        s3.put_object(Bucket=bucket, Key=f"{prefix}part-{index:05d}.parquet", Body=body)
    digest = "sha256:" + "ab" * 32
    doc = {
        "manifest_version": "1.0",
        "batch_id": batch,
        "tenant_id": tenant,
        "source_id": source,
        "channel": "FILE",
        "connector": {"id": parser.split("/")[0], "version": "1"},
        "extracted_at": "2026-12-04T09:30:00Z",
        "streams": [
            {
                "stream": stream,
                "source_locator": {"file": "members.csv"},
                "landing_uris": [f"s3://{bucket}/tenants/{tenant}/landing/{source}/u"],
                "bronze_uri": f"s3://{bucket}/{prefix}",
                "row_count": total,
                "schema_snapshot_hash": digest,
                "checksums": {"bronze": digest},
                "warnings": warnings or [],
            }
        ],
        "consent_record_id": None,
        "producer": {"service": "parse-worker", "version": "0.0.1", "workflow_id": "wf:ingest:test"},
    }
    key = f"{zone}{source}/_manifests/batch={batch}.json"
    s3.put_object(Bucket=bucket, Key=key, Body=manifest_bytes(doc))
    await registry.register_batch(RegisterBatchInput(org["id"], tenant, key))
    if profile:
        await registry.profile_batch(ProfileBatchInput(org["id"], tenant, batch))
    ctx = TenantContext(uuid.UUID(org["id"]), tenant)
    async with registry.tenant_db(ctx) as conn:
        dataset = await conn.fetchval(
            "SELECT id FROM raw_registry.raw_dataset WHERE batch_id = $1", uuid.UUID(batch)
        )
    return SeededDataset(batch, str(dataset), source, stream, f"s3://{bucket}/{prefix}", total)


@dataclass(frozen=True)
class Table:
    """A database's table for ``seed_tables``."""

    columns: dict[str, list[str | None]]
    key: tuple[str, ...]
    foreign: tuple[
        tuple[str, str, str], ...
    ] = ()  # (its column, the table it refers to, that table's column)


async def seed_tables(
    registry: Any,
    s3: Any,
    org: dict[str, Any],
    tables: dict[str, Table],
    *,
    source_id: str | None = None,
    extracted_at: str = "2026-12-04T09:30:00Z",
) -> dict[str, SeededDataset]:
    """One batch of a database source for ``org``, a stream per table with its key and foreign keys, registered and
    profiled through ``registry`` as the control worker does with what the acquire worker wrote."""
    from dcs_common.tenant import TenantContext
    from dcs_contracts.manifest import manifest_bytes, version_for
    from dcs_contracts.workflows import ProfileBatchInput, RegisterBatchInput

    bucket, tenant = registry.settings.s3_bucket, org["tenant_id"]
    batch, source = str(uuid.uuid4()), source_id or str(uuid.uuid4())
    zone, digest = f"tenants/{tenant}/bronze/", "sha256:" + "ab" * 32
    streams: list[Any] = []
    for name, table in tables.items():
        prefix = f"{zone}{source}/{name}/batch={batch}/"
        body = bronze_part(
            table.columns, 1, name=name, parser="postgres/1.0.0", originals=None, row_group_rows=1_000
        )
        s3.put_object(Bucket=bucket, Key=f"{prefix}part-00000.parquet", Body=body)
        entry: dict[str, Any] = {
            "stream": name,
            "source_locator": {"stream": name, "table": name},
            "landing_uris": [f"s3://{bucket}/tenants/{tenant}/landing/{source}/{name}"],
            "bronze_uri": f"s3://{bucket}/{prefix}",
            "row_count": len(next(iter(table.columns.values()))),
            "schema_snapshot_hash": digest,
            "checksums": {"bronze": digest},
            "warnings": [],
            "primary_key": list(table.key),
        }
        if table.foreign:
            entry["foreign_keys"] = [
                {"columns": [ours], "stream": parent, "referred_columns": [theirs]}
                for ours, parent, theirs in table.foreign
            ]
        streams.append(entry)
    doc = {
        "manifest_version": version_for(streams),
        "batch_id": batch,
        "tenant_id": tenant,
        "source_id": source,
        "channel": "DATABASE",
        "connector": {"id": "postgres", "version": "1.0.0"},
        "extracted_at": extracted_at,
        "streams": streams,
        "consent_record_id": None,
        "producer": {"service": "acquire-worker", "version": "0.0.1", "workflow_id": "wf:sync:test"},
    }
    key = f"{zone}{source}/_manifests/batch={batch}.json"
    s3.put_object(Bucket=bucket, Key=key, Body=manifest_bytes(doc))
    await registry.register_batch(RegisterBatchInput(org["id"], tenant, key))
    await registry.profile_batch(ProfileBatchInput(org["id"], tenant, batch))
    async with registry.tenant_db(TenantContext(uuid.UUID(org["id"]), tenant)) as conn:
        rows = await conn.fetch(
            "SELECT id, stream, row_count FROM raw_registry.raw_dataset WHERE batch_id = $1", uuid.UUID(batch)
        )
    uris = {s["stream"]: s["bronze_uri"] for s in streams}
    return {
        r["stream"]: SeededDataset(
            batch, str(r["id"]), source, r["stream"], uris[r["stream"]], r["row_count"]
        )
        for r in rows
    }


@dataclass(frozen=True)
class SeededDocument:
    batch_id: str
    text_dataset_id: str
    table_dataset_id: str
    document_id: str | None  # None when not indexed
    fields_dataset_id: str | None = None  # an image's invoice or receipt fields (ADR-0030)


async def seed_document(
    registry: Any,
    s3: Any,
    org: dict[str, Any],
    blocks: list[tuple[int | None, str, int | None, str]],
    *,
    file: str = "report.pdf",
    unit: str | None = "page",
    archive_member: str | None = None,
    index: bool = True,
    parser: str = "documents/1",
) -> SeededDocument:
    """One document as the documents parser and the ingest worker leave it (ADR-0028): a table dataset and the
    ``text`` dataset (``blocks`` = ``(page, kind, level, text)`` in reading order) in one registered batch, then (by
    default) ``registry.index_documents`` as the control worker runs it. With ``parser="images/1"`` it is an image
    (ADR-0030), with a ``fields`` dataset between the table and the text."""
    from dcs_common.tenant import TenantContext
    from dcs_contracts.manifest import manifest_bytes
    from dcs_contracts.workflows import IndexDocumentsInput, RegisterBatchInput

    bucket, tenant = registry.settings.s3_bucket, org["tenant_id"]
    batch, source = str(uuid.uuid4()), str(uuid.uuid4())
    zone = f"tenants/{tenant}/bronze/"
    digest = "sha256:" + "cd" * 32
    origin: dict[str, str] = {"file": file} | ({"archive_member": archive_member} if archive_member else {})
    counters: dict[int | None, int] = {}
    locators: list[str] = []
    for page, *_ in blocks:
        counters[page] = counters.get(page, 0) + 1
        locators.append(
            f"{unit}={page},block={counters[page]}"
            if unit and page is not None
            else f"block={len(locators) + 1}"
        )
    text_columns: dict[str, list[str | None]] = {
        **({unit: [None if b[0] is None else str(b[0]) for b in blocks]} if unit else {}),
        "kind": [b[1] for b in blocks],
        "level": [None if b[2] is None else str(b[2]) for b in blocks],
        "text": [b[3] for b in blocks],
    }
    tables: list[tuple[str, str, dict[str, list[str | None]], dict[str, Any]]] = [
        (
            "t001_page_1_table_1",
            "page 1 table 1",
            {"region": ["North"], "q1": ["1,200"]},
            {"page": 1, "table": 1},
        ),
    ]
    if parser.startswith("images/"):
        fields: dict[str, list[str | None]] = {
            "field": ["document_type", "total"],
            "value": ["invoice", "1,180.00"],
            "evidence": ["TAX INVOICE", "Total 1,180.00"],
            "check": [None, "subtotal + taxes = total"],
        }
        tables.append((f"t{len(tables) + 1:03d}_fields", "fields", fields, {"content": "fields"}))
    text_stream = f"t{len(tables) + 1:03d}_text"
    tables.append((text_stream, "text", text_columns, {"content": "text"}))
    streams = []
    for stream, name, columns, locator in tables:
        prefix = f"{zone}{source}/{stream}/batch={batch}/"
        rows = len(next(iter(columns.values())))
        body = bronze_part(
            columns,
            1,
            name=name,
            parser=parser,
            originals=None,
            row_group_rows=1_000,
            locators=(
                locators
                if stream == text_stream
                else [f"page=1,line={n + 1}" for n in range(rows)]
                if name == "fields"
                else ["page=1,table=1,row=2"]
            ),
        )
        s3.put_object(Bucket=bucket, Key=f"{prefix}part-00000.parquet", Body=body)
        streams.append(
            {
                "stream": stream,
                "source_locator": {**locator, **origin},
                "landing_uris": [f"s3://{bucket}/tenants/{tenant}/landing/{source}/u"],
                "bronze_uri": f"s3://{bucket}/{prefix}",
                "row_count": rows,
                "schema_snapshot_hash": digest,
                "checksums": {"bronze": digest},
                "warnings": [],
            }
        )
    doc = {
        "manifest_version": "1.0",
        "batch_id": batch,
        "tenant_id": tenant,
        "source_id": source,
        "channel": "FILE",
        "connector": {"id": "documents", "version": "1"},
        "extracted_at": "2026-12-05T09:30:00Z",
        "streams": streams,
        "consent_record_id": None,
        "producer": {"service": "parse-worker", "version": "0.0.1", "workflow_id": "wf:ingest:test"},
    }
    key = f"{zone}{source}/_manifests/batch={batch}.json"
    s3.put_object(Bucket=bucket, Key=key, Body=manifest_bytes(doc))
    await registry.register_batch(RegisterBatchInput(org["id"], tenant, key))
    if index:
        await registry.index_documents(IndexDocumentsInput(org["id"], tenant, batch))
    ctx = TenantContext(uuid.UUID(org["id"]), tenant)
    async with registry.tenant_db(ctx) as conn:
        ids = {
            r["stream"]: str(r["id"])
            for r in await conn.fetch(
                "SELECT stream, id FROM raw_registry.raw_dataset WHERE batch_id = $1", uuid.UUID(batch)
            )
        }
        document = await conn.fetchval(
            "SELECT id FROM documents.document WHERE dataset_id = $1", uuid.UUID(ids[text_stream])
        )
    fields_id = next((v for k, v in ids.items() if k.endswith("_fields")), None)
    return SeededDocument(
        batch,
        ids[text_stream],
        ids["t001_page_1_table_1"],
        None if document is None else str(document),
        fields_id,
    )


# ----------------------------------------------------------------------------------------------- core (P2-T13a)
async def seed_core(
    registry: Any,
    org: dict[str, Any],
    table: str,
    values: dict[str, Any],
    *,
    dataset: SeededDataset | None = None,
    record_id: uuid.UUID | None = None,
    source_pk: str = "1",
    attributes: dict[str, Any] | None = None,
    deleted: bool = False,
) -> str:
    """Write a version of one core record as the loader does (ADR-0046), as ``<tenant>_rw``. ``values`` maps column
    names to values of the column's type. For a dimension, a current version of ``record_id`` is closed first (SCD-2),
    so seeding the same record twice gives it a history; a fact is one row with no history (ADR-0058). The record
    comes from ``dataset``'s batch and stream when one is given."""
    import json
    from datetime import UTC, datetime

    from dcs_cbm.entities import CBM
    from dcs_cbm.model import EntityKind, qi
    from dcs_common.tenant import TenantContext

    record = record_id or uuid.uuid4()
    now = datetime.now(UTC)
    source, stream = (dataset.source_id, dataset.stream) if dataset else ("seeded", "t001_seeded")
    batch = uuid.UUID(dataset.batch_id) if dataset else uuid.uuid4()
    refs = json.dumps([{"source_id": source, "stream": stream, "source_pk": source_pk}])
    names = list(values)
    dimension = CBM.entity(table).meta.kind is EntityKind.DIMENSION
    system = ["id", "attributes", "source_refs", "is_deleted", "tps_version", "batch_id"]
    columns = ", ".join([*(qi(n) for n in names), *system, *(["valid_from"] if dimension else [])])
    marks = ", ".join(f"${i}" for i in range(1, len(names) + 1))
    n = len(names)
    tail = f"${n + 1}, ${n + 2}::jsonb, ${n + 3}::jsonb, ${n + 4}, 'tps-test', ${n + 5}"
    args: list[Any] = [*values.values(), record, json.dumps(attributes or {}), refs, deleted, batch]
    if dimension:
        tail += f", ${n + 6}"
        args.append(now)
    ctx = TenantContext(uuid.UUID(org["id"]), org["tenant_id"])
    async with registry.tenant_db(ctx) as conn, conn.transaction():
        if dimension:
            await conn.execute(
                f"UPDATE core.{qi(table)} SET valid_to = $2, is_current = false WHERE id = $1 AND is_current",
                record,
                now,
            )
        await conn.execute(
            f"INSERT INTO core.{qi(table)} ({columns}) VALUES ({marks}{', ' if names else ''}{tail})", *args
        )
    return str(record)


# --------------------------------------------------------------------------------------------- reviews (P2-T8a)
async def seed_review(
    registry: Any,
    org: dict[str, Any],
    dataset: SeededDataset,
    *,
    kind: str = "mapping_spec",
    payload: dict[str, Any] | None = None,
    status: str = "open",
) -> str:
    """A review item about ``dataset``, as the mapping worker opens one (ADR-0063), as ``<tenant>_rw``."""
    import json

    from dcs_common.tenant import TenantContext

    item = uuid.uuid4()
    ctx = TenantContext(uuid.UUID(org["id"]), org["tenant_id"])
    async with registry.tenant_db(ctx) as conn:
        await conn.execute(
            "INSERT INTO raw_registry.review_item (id, dataset_id, kind, status, payload, resolved_at) "
            "VALUES ($1, $2, $3, $4, $5::jsonb, CASE WHEN $4 = 'open' THEN NULL ELSE now() END)",
            item,
            uuid.UUID(dataset.dataset_id),
            kind,
            status,
            json.dumps(payload or {}),
        )
    return str(item)


async def seed_tool_run(
    registry: Any,
    org: dict[str, Any],
    tool_id: str = "ref.revenue_by_month",
    *,
    title: str = "Revenue by month",
) -> str:
    """A succeeded run of ``tool_id`` with one insight, one log line and one file (``main``, its object never put), as
    the tool runner keeps them (ADR-0088, ADR-0102), as ``<tenant>_rw``."""
    import json

    from dcs_common.tenant import TenantContext

    run_id = f"run_{uuid.uuid4().hex}"
    ctx = TenantContext(uuid.UUID(org["id"]), org["tenant_id"])
    async with registry.tenant_db(ctx) as conn:
        await conn.execute(
            "INSERT INTO results.tool_run (id, tool_id, tool_version, image_digest, trigger_type, limits, status, "
            "exit_code, result_status, started_at, finished_at, seconds) VALUES ($1, $2, '0.1.0', $3, 'manual', "
            "'{}'::jsonb, 'succeeded', 0, 'ok', now(), now(), 1.5)",
            run_id,
            tool_id,
            "sha256:" + "e" * 64,
        )
        await conn.execute(
            "INSERT INTO results.insight (run_id, key, position, tool_id, title, importance, body) "
            "VALUES ($1, 'main', 0, $2, $3, 'medium', $4::jsonb)",
            run_id,
            tool_id,
            title,
            json.dumps({"id": "main", "title": title, "importance": "medium", "blocks": []}),
        )
        await conn.execute(
            "INSERT INTO results.tool_run_log (run_id, attempt, seq, level, msg) VALUES ($1, 1, 0, 'info', $2)",
            run_id,
            title,
        )
        await conn.execute(
            "INSERT INTO results.artifact (run_id, key, kind, file, object_key) "
            "VALUES ($1, 'main', 'csv', 'main.csv', $2)",
            run_id,
            f"tenants/{org['tenant_id']}/exports/tool-runs/{run_id}/main.csv",
        )
    return run_id


async def seed_proposal(
    registry: Any, org: dict[str, Any], run_id: str, *, level: int = 1, title: str = "Send reminders"
) -> str:
    """An open action proposal the run kept (``ap_<level>``), as the tool runner keeps one (ADR-0088), as
    ``<tenant>_rw``; its ID."""
    import json

    from dcs_common.tenant import TenantContext

    key = f"ap_{level}"
    doc = {"id": key, "title": title, "governance_level": level, "rationale": title}
    ctx = TenantContext(uuid.UUID(org["id"]), org["tenant_id"])
    async with registry.tenant_db(ctx) as conn:
        found = await conn.fetchval(
            "INSERT INTO results.action_proposal (run_id, key, tool_id, title, governance_level, body) "
            "SELECT id, $2, tool_id, $3, $4, $5::jsonb FROM results.tool_run WHERE id = $1 RETURNING id",
            run_id,
            key,
            title,
            level,
            json.dumps(doc),
        )
    return str(found)


async def insight_of(registry: Any, org: dict[str, Any], run_id: str, key: str = "main") -> str:
    """The ID of the insight ``key`` the run kept (``seed_tool_run`` keeps ``main``)."""
    from dcs_common.tenant import TenantContext

    ctx = TenantContext(uuid.UUID(org["id"]), org["tenant_id"])
    async with registry.tenant_db(ctx) as conn:
        found = await conn.fetchval(
            "SELECT id FROM results.insight WHERE run_id = $1 AND key = $2", run_id, key
        )
    return str(found)


def passed_cases() -> list[dict[str, Any]]:
    """A contract-test report's cases that pass: the manifest and each fixture (ADR-0111)."""
    from dcs_contracts.contract_test import FIXTURES

    checked = {
        "case": "manifest",
        "passed": True,
        "outcome": "checked",
        "errors": [],
        "notes": [],
        "seconds": None,
    }
    runs: list[dict[str, Any]] = [
        {"case": f, "passed": True, "outcome": "succeeded", "errors": [], "notes": [], "seconds": 0.1}
        for f in FIXTURES
    ]
    return [checked, *runs]


async def publish(control: Any, tool_id: str, version: str) -> dict[str, Any]:
    """An imported version published as staff publish it once its contract test passed (ADR-0112): a passing report
    kept as ``contract.record`` keeps it, then M-09's publish route. ``control`` is the tests' control harness."""
    from control_api.contract_tests import keep_report

    if await keep_report(control.state.db, tool_id, version, passed_cases()) is not False:  # type: ignore[arg-type]
        raise AssertionError(f"no version {tool_id} {version} to publish")
    headers = control.auth(control.tokens.staff("staff_ops-publish", ["staff_ops"], mfa=True))
    r = await control.client.post(
        f"/v1/admin/registry/tools/{tool_id}/versions/{version}/publish", headers=headers
    )
    if r.status_code != 200:
        raise AssertionError(r.text)
    published: dict[str, Any] = r.json()
    return published


async def seed_connector(cluster: ClusterUrls, spec: dict[str, Any]) -> None:
    """A connector version as the acquire worker records it when it starts (ADR-0117): once per ID and version.

    The spec must keep to the contract, as a shipped connector's does: every route that lists connectors reads it.
    """
    import hashlib
    import json

    from sqlalchemy.dialects.postgresql import insert

    from control_api.models import ConnectorVersion
    from dcs_contracts.connector_spec import validate_spec

    validate_spec(spec)
    canonical = json.dumps(spec, sort_keys=True, separators=(",", ":"), ensure_ascii=False)  # as the worker's
    db = Database(cluster.control("dcs_control_acquire"), pool_size=1)
    try:
        async with db.platform_tx() as s:
            await s.execute(
                insert(ConnectorVersion)
                .values(
                    connector_id=spec["connector"],
                    version=spec["version"],
                    spec=spec,
                    spec_sha256=hashlib.sha256(canonical.encode()).hexdigest(),
                )
                .on_conflict_do_nothing()
            )
    finally:
        await db.dispose()


async def seed_activation(
    db: Database,
    org_id: str | uuid.UUID,
    tool_id: str,
    pinned_version: str,
    *,
    tier: str = "PRIMARY",
    status: str = "active",
) -> None:
    """The tool in the organisation's toolkit, pinned to ``pinned_version`` (``1.4``), as an activation leaves it
    (ADR-0093), without the recommendation it follows; an existing activation is changed to match."""
    from datetime import UTC, datetime

    from sqlalchemy.dialects.postgresql import insert

    from control_api.models import ToolActivation
    from dcs_common.ids import uuid7

    values = {
        "pinned_version": pinned_version,
        "tier": tier,
        "status": status,
        "updated_at": datetime.now(UTC),
    }
    async with db.platform_tx() as s:
        await s.execute(
            insert(ToolActivation)
            .values(
                id=uuid7(),
                org_id=uuid.UUID(str(org_id)),
                tool_id=tool_id,
                recommendation_version=1,
                activated_by="staff:test",
                **values,
            )
            .on_conflict_do_update(index_elements=["org_id", "tool_id"], set_=values)
        )


# --------------------------------------------------------------------------------- DRP snapshots (P2-T12)
DRP_DOMAINS = (
    "party",
    "sales",
    "commerce",
    "finance",
    "marketing",
    "web",
    "support",
    "people",
    "operations",
    "communication",
    "generic",
)


async def seed_drp(
    registry: Any,
    org: dict[str, Any],
    *,
    generated_at: Any = None,
    locations: int = 0,
    entities: dict[str, Any] | None = None,
    revenue_model: list[str] | None = None,
) -> dict[str, Any]:
    """A Data Readiness Profile snapshot as the transform worker keeps one (ADR-0070), as ``<tenant>_rw``: a valid
    v1 document of a tenant whose core is empty but for ``locations``, unless ``entities`` (and the revenue model
    they imply) say otherwise."""
    import hashlib
    import json
    from datetime import UTC, datetime

    from dcs_cbm import CBM_VERSION
    from dcs_common.tenant import TenantContext

    at = generated_at or datetime.now(UTC)
    doc: dict[str, Any] = {
        "drp_version": "1.0",
        "tenant_id": org["tenant_id"],
        "generated_at": at.isoformat().replace("+00:00", "Z"),
        "tps_version": "0.0.0",
        "cbm_version": CBM_VERSION,
        "business_signals": {
            "revenue_model": revenue_model or [],
            "b2c_ratio": None,
            "locations": locations,
            "currencies": [],
            "channels": [],
        },
        "entities": entities if entities is not None else {"invoice": {"present": False}},
        "domains": dict.fromkeys(DRP_DOMAINS, "MISSING"),
    }
    steady = {k: v for k, v in doc.items() if k != "generated_at"}
    digest = "sha256:" + hashlib.sha256(json.dumps(steady, sort_keys=True).encode()).hexdigest()
    ctx = TenantContext(uuid.UUID(org["id"]), org["tenant_id"])
    async with registry.tenant_db(ctx) as conn:
        await conn.execute(
            "INSERT INTO drp.snapshot (generated_at, drp_version, tps_version, cbm_version, content_hash, drp) "
            "VALUES ($1, '1.0', '0.0.0', $2, $3, $4::jsonb)",
            at,
            CBM_VERSION,
            digest,
            json.dumps(doc),
        )
    return doc


# --------------------------------------------------------------------------------- mapping specs (P2-T8b1)
async def seed_spec(
    registry: Any,
    org: dict[str, Any],
    dataset: SeededDataset,
    *,
    status: str = "DRAFT",
    target_entity: str = "person",
) -> str:
    """A Mapping Spec version of ``dataset`` with the columns its document must agree with (tenant migration 0005), as
    ``<tenant>_rw``. Its fields are not checked: decisions and isolation tests only need the row."""
    import json

    from dcs_common.tenant import TenantContext

    spec = uuid.uuid4()
    doc = {
        "mapping_spec_version": "1.0.0",
        "dataset_id": dataset.dataset_id,
        "target_entity": target_entity,
        "version": 1,
        "status": status,
        "source_pk": 'col("id")',
        "fields": [],
        "provenance": {"proposer": "rules:seeded@1"},
    }
    ctx = TenantContext(uuid.UUID(org["id"]), org["tenant_id"])
    async with registry.tenant_db(ctx) as conn:
        await conn.execute(
            "INSERT INTO mapping.mapping_spec (id, dataset_id, version, status, target_entity, spec, cbm_version, "
            "proposed_by) VALUES ($1, $2, 1, $3, $4, $5::jsonb, 'seeded', 'rules:seeded@1')",
            spec,
            uuid.UUID(dataset.dataset_id),
            status,
            target_entity,
            json.dumps(doc),
        )
    return str(spec)


# ---------------------------------------------------------------- a stand-in for Temporal's schedules


@dataclass
class FakeHandle:
    held: FakeSchedules
    schedule_id: str

    async def delete(self) -> None:
        if self.schedule_id not in self.held.schedules:
            raise RPCError("schedule not found", RPCStatusCode.NOT_FOUND, b"")
        del self.held.schedules[self.schedule_id]
        self.held.calls.append(("delete", self.schedule_id))

    async def update(self, updater: Any) -> None:
        made: ScheduleUpdate = updater(None)
        self.held.schedules[self.schedule_id] = made.schedule
        self.held.calls.append(("update", self.schedule_id))

    async def pause(self, note: str | None = None) -> None:
        self._state(True, note)

    async def unpause(self, note: str | None = None) -> None:
        self._state(False, note)

    def _state(self, paused: bool, note: str | None) -> None:
        held = self.held.schedules[self.schedule_id]
        held.state = replace(held.state, paused=paused, note=note)
        self.held.calls.append(("pause" if paused else "unpause", self.schedule_id))


@dataclass
class FakeSchedules:
    """What ``schedules.apply`` needs of a Temporal client (ADR-0103): schedules by ID, and each call made."""

    schedules: dict[str, Schedule] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)

    def get_schedule_handle(self, schedule_id: str) -> FakeHandle:
        return FakeHandle(self, schedule_id)

    async def create_schedule(self, schedule_id: str, schedule: Schedule) -> None:
        if schedule_id in self.schedules:
            raise ScheduleAlreadyRunningError()
        self.schedules[schedule_id] = schedule
        self.calls.append(("create", schedule_id))
