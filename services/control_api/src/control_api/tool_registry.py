"""The tool registry (SPEC §7.2, M-09; P3-T2a, ADR-0085): tools imported by image digest, in ``tool`` and
``tool_version``.

Staff import a version by naming an image in the deployment's OCI registry: a repository and a digest, never a tag
(a tag can move). ``oci.read_image`` reads ``/dcs/manifest.json`` from the image's layers over the registry API,
without running anything, and the manifest must keep to the Tool Manifest contract and to the CBM this release
carries (its DRP paths and ``engine_api_v1`` views, ADR-0082), at ERI 1.0. The tool's ID and version come from the
manifest.

A version never changes: importing the same digest again returns the version already there (``created`` false), and
a different image under a version already imported is refused (409). Each import is audited in the platform chain.
A new version is ``imported``, and its contract test starts once the import is committed (``run_contract_test``,
P3-T2b2a, ADR-0111): ``ContractTestWorkflow`` keeps the report with the version and rejects one that fails.

Publishing (P3-T2b2b, ADR-0112): staff publish an imported version whose contract test passed. Only published
versions are offered, activated, scheduled and run; the tool's ``latest_version`` is its newest published release.
Staff may start a version's contract test again (``start_contract_test``) while it is imported or published: one that
never reported, or a published one against this release's fixtures. A new report never changes a published version.

Signatures (P3-T2b1, ADR-0110): an image is imported only when cosign signed it with this environment's key, the
panel's ``electricals.tool_signing_key``. Without a key nothing is imported (503: fail closed); an image without a
signature by that key answers 422. The key's fingerprint is kept in the version's image facts and its audit.

Retiring (ADR-0110 §4): staff retire a version (``imported`` or ``published``: it never runs again and is never
assessed; the tool's ``latest_version`` moves to the newest published release left) or a whole tool (every such
version, and the tool, which takes no new versions). Retiring is for good and audited; a retired row stays.

Registry problems (unreachable, refused) answer 502 so staff can try again; an image that cannot be a tool answers
422 with the reason, and a manifest that breaks the contract lists each rule it breaks (paths and rules, never
values). The registry address is the deployment's (``tool_registry_url``); staging and production reach it over
https only.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import UTC, datetime
from functools import cache
from typing import Any, Final

import httpx
from cryptography.hazmat.primitives.asymmetric import ec
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text

from control_api import audit, cosign, oci
from control_api.concierge import staff_name
from control_api.deps import StaffContext
from control_api.models import Tool, ToolVersion
from control_api.state import AppState
from dcs_cbm.codegen import read_lock
from dcs_common.problem import ProblemError, conflict, not_found
from dcs_contracts.tool_manifest import ERI_VERSION, manifest_errors
from dcs_contracts.workflows import (
    CONTRACT_TEST_WORKFLOW,
    TOOLS_TASK_QUEUE,
    ContractTestInput,
    contract_test_id,
)

log = logging.getLogger(__name__)

IMPORTED_ACTION = "tool.version_imported"
PUBLISHED_ACTION = "tool.version_published"
TEST_REQUESTED_ACTION = "tool.contract_test_requested"
VERSION_RETIRED_ACTION = "tool.version_retired"
TOOL_RETIRED_ACTION = "tool.retired"
SIGNING_KEY: Final = "electricals.tool_signing_key"
RETIRABLE: Final = ("imported", "published")
TESTABLE: Final = RETIRABLE  # what a contract test may run for again (ADR-0112)
SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?$")
TIMEOUT = httpx.Timeout(30.0, read=120.0)


class ImportIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repository: str = Field(min_length=1, max_length=255, examples=["tools/ref.revenue_by_month"])
    digest: str = Field(min_length=71, max_length=71, examples=["sha256:" + "0" * 64])


class VersionRow(BaseModel):
    id: str
    version: str
    status: str
    repository: str
    image_digest: str
    eri_version: str
    imported_by: str
    imported_at: datetime
    published_at: datetime | None = None
    retired_at: datetime | None = None


class VersionOut(VersionRow):
    tool_id: str
    manifest: dict[str, Any]
    image: dict[str, Any]  # platform, user, entrypoint, environment variable names, layers, size
    contract_test: dict[str, Any] | None = None


class ImportOut(VersionOut):
    created: bool  # False: this digest was imported already, and that version is returned


class ContractTestOut(BaseModel):
    tool_id: str
    version: str
    workflow_id: str  # ``ContractTestWorkflow``'s: the report lands in the version's ``contract_test``


class ToolRow(BaseModel):
    id: str
    name: str
    category: str
    kind: str | None  # the newest version's
    status: str
    latest_version: str | None  # the newest published version
    newest_version: str | None  # the newest version imported, whatever its status
    version_count: int
    created_at: datetime
    updated_at: datetime | None = None


class ToolList(BaseModel):
    items: list[ToolRow]


class ToolDetail(ToolRow):
    versions: list[VersionRow]  # newest first


@cache
def cbm_names() -> tuple[frozenset[str], frozenset[str]]:
    """The CBM's entities and ``engine_api_v1`` views, from the schema lock this release carries."""
    lock = read_lock()
    if lock is None:  # pragma: no cover - the package always ships its lock
        raise RuntimeError("dcs_cbm ships no schema lock")
    entities = lock["entities"]
    return frozenset(entities), frozenset(name for name, e in entities.items() if e.get("view"))


def semver_key(version: str) -> tuple[int, int, int, int, str]:
    """Orders versions: a pre-release comes before its release."""
    found = SEMVER.fullmatch(version)
    if found is None:
        raise ValueError(version)
    major, minor, patch, pre = found.groups()
    return int(major), int(minor), int(patch), 0 if pre else 1, pre or ""


def registry_client(state: AppState) -> httpx.AsyncClient:
    url = state.settings.tool_registry_url
    if state.settings.is_production_like and not url.startswith("https://"):
        raise ProblemError(
            503,
            slug="tool-registry-not-https",
            detail="This deployment's tool registry is not reached over https.",
        )
    return httpx.AsyncClient(
        base_url=url,
        transport=state.tool_registry_transport,
        timeout=TIMEOUT,
        follow_redirects=True,  # a registry may serve blobs from its storage (ECR: S3); every blob is checked
        headers={"User-Agent": "dcs-control-api"},
    )


def _version_row(v: ToolVersion) -> dict[str, Any]:
    return {
        "id": str(v.id),
        "version": v.version,
        "status": v.status,
        "repository": v.repository,
        "image_digest": v.image_digest,
        "eri_version": v.eri_version,
        "imported_by": v.imported_by,
        "imported_at": v.imported_at,
        "published_at": v.published_at,
        "retired_at": v.retired_at,
    }


def version_out(v: ToolVersion) -> VersionOut:
    return VersionOut(
        **_version_row(v),
        tool_id=v.tool_id,
        manifest=v.manifest,
        image=v.image,
        contract_test=v.contract_test,
    )


async def signing_key(state: AppState) -> ec.EllipticCurvePublicKey:
    """The key every tool image must be signed with; 503 while the panel holds none (or one it cannot use)."""
    text = await state.config.get_str(SIGNING_KEY)
    if not text:
        raise ProblemError(
            503,
            slug="tool-signing-key-missing",
            detail="No tool signing key is set (Electricals: Tool signing key), so no image can be checked.",
        )
    try:
        return cosign.public_key(text)
    except ValueError:
        raise ProblemError(
            503,
            slug="tool-signing-key-invalid",
            detail="The panel's tool signing key cannot be read as a cosign public key.",
        ) from None


async def _read(state: AppState, body: ImportIn) -> tuple[oci.Image, str]:
    """The image and the fingerprint of the key that signed it: the signature first, before any layer is read."""
    try:
        oci.check_reference(body.repository, body.digest)
    except oci.ImageError as e:
        raise ProblemError(422, slug="invalid-image-reference", detail=e.reason) from None
    key = await signing_key(state)
    async with registry_client(state) as client:
        try:
            await cosign.verify(client, body.repository, body.digest, key)
        except cosign.SignatureError as e:
            if e.upstream:
                raise ProblemError(
                    502,
                    slug="tool-registry-unavailable",
                    detail=f"The tool registry could not be read: {e.reason}.",
                ) from None
            raise ProblemError(
                422, slug="image-not-signed", detail=f"The image is refused: {e.reason}."
            ) from None
        try:
            return await oci.read_image(client, body.repository, body.digest), cosign.fingerprint(key)
        except oci.ImageError as e:
            if e.upstream:
                raise ProblemError(
                    502,
                    slug="tool-registry-unavailable",
                    detail=f"The tool registry could not be read: {e.reason}.",
                ) from None
            raise ProblemError(
                422, slug="image-rejected", detail=f"The image cannot be a tool: {e.reason}."
            ) from None


def _checked(doc: Any) -> dict[str, Any]:
    """The manifest when it keeps to the contract, the CBM and this release's ERI; a 422 that says why otherwise."""
    if (
        isinstance(doc, dict)
        and isinstance(doc.get("eri_version"), str)
        and doc["eri_version"] != ERI_VERSION
    ):
        raise ProblemError(
            422,
            slug="eri-unsupported",
            detail=f"The tool is built against ERI {doc['eri_version'][:16]}; this release runs ERI {ERI_VERSION}.",
        )
    entities, views = cbm_names()
    errors = manifest_errors(doc, entities=entities, views=views)
    if errors:
        raise ProblemError(
            422,
            slug="manifest-invalid",
            detail="The image's /dcs/manifest.json breaks the Tool Manifest contract.",
            errors=errors,
        )
    manifest: dict[str, Any] = doc
    return manifest


async def _by_digest(state: AppState, digest: str) -> ToolVersion | None:
    async with state.db.platform_tx() as s:
        found: ToolVersion | None = await s.scalar(
            select(ToolVersion).where(ToolVersion.image_digest == digest)
        )
        return found


async def run_contract_test(workflows: Any, tool_id: str, version: str, again: str = "") -> bool:
    """Starts the version's contract test (ADR-0111) once its import is committed; logs instead of failing when
    Temporal cannot be reached (the version stays imported, without a report)."""
    try:
        await workflows.start(
            CONTRACT_TEST_WORKFLOW,
            ContractTestInput(tool_id, version),
            workflow_id=contract_test_id(tool_id, version, again),
            task_queue=TOOLS_TASK_QUEUE,
        )
    except Exception as exc:  # noqa: BLE001 - whatever the client raised, the committed import stands
        log.warning("contract test not started", extra={"tool_id": tool_id, "error": type(exc).__name__})
        return False
    return True


async def _lock(s: Any, tool_id: str) -> None:
    """One change to a tool at a time: imports and retirements wait for each other."""
    await s.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"tool:{tool_id}"}
    )


async def import_version(state: AppState, ctx: StaffContext, body: ImportIn) -> ImportOut:
    """Import ``repository@digest`` as a new version, or return the version that digest already is."""
    existing = await _by_digest(state, body.digest)
    if existing is not None:
        return ImportOut(**version_out(existing).model_dump(), created=False)
    image, signed_by = await _read(state, body)
    manifest = _checked(image.tool_manifest)
    tool_id, version = manifest["id"], manifest["version"]
    major, minor, patch, _, pre = semver_key(version)
    now = datetime.now(UTC)
    async with state.db.platform_tx() as s:
        # one import per tool at a time: two staff importing the same version wait for each other here
        await _lock(s, tool_id)
        same: ToolVersion | None = await s.scalar(
            select(ToolVersion).where(ToolVersion.tool_id == tool_id, ToolVersion.version == version)
        )
        if same is not None:
            if same.image_digest == body.digest:
                return ImportOut(**version_out(same).model_dump(), created=False)
            raise conflict(
                f"{tool_id} {version} was imported from another image. A version never changes: give the image a "
                "new version.",
                slug="version-exists",
            )
        tool = await s.get(Tool, tool_id, with_for_update=True)
        if tool is None:
            tool = Tool(id=tool_id, name=manifest["name"], category=manifest["category"], status="active")
            s.add(tool)
        elif tool.status == "retired":
            raise conflict(f"{tool_id} is retired and takes no new versions.", slug="tool-retired")
        else:
            known = (await s.scalars(select(ToolVersion.version).where(ToolVersion.tool_id == tool_id))).all()
            if all(semver_key(version) > semver_key(v) for v in known):  # the newest version names the tool
                tool.name, tool.category, tool.updated_at = manifest["name"], manifest["category"], now
        row = ToolVersion(
            tool_id=tool_id,
            version=version,
            major=major,
            minor=minor,
            patch=patch,
            prerelease=pre or None,
            repository=image.repository,
            image_digest=image.digest,
            manifest=manifest,
            eri_version=manifest["eri_version"],
            image={**image.facts(), "signed_by": signed_by},
            status="imported",
            imported_by=staff_name(ctx),
            imported_at=now,
        )
        s.add(row)
        await s.flush()
        await audit.emit(
            s,
            actor=ctx.actor,
            action=IMPORTED_ACTION,
            org_id=None,
            target_type="tool_version",
            target_id=f"{tool_id}@{version}",
            details={
                "tool_id": tool_id,
                "version": version,
                "repository": image.repository,
                "digest": image.digest,
                "eri_version": manifest["eri_version"],
                "signed_by": signed_by,
            },
        )
        return ImportOut(**version_out(row).model_dump(), created=True)


async def latest_published(s: Any, tool_id: str) -> str | None:
    """The tool's newest published release (never a pre-release): what ``tool.latest_version`` holds."""
    found = (
        await s.scalars(
            select(ToolVersion.version).where(
                ToolVersion.tool_id == tool_id,
                ToolVersion.status == "published",
                ToolVersion.prerelease.is_(None),
            )
        )
    ).all()
    return max(found, key=semver_key, default=None)


async def retire_version(
    state: AppState, ctx: StaffContext, tool_id: str, version: str
) -> tuple[VersionOut, bool]:
    """Retires one version for good; ``False`` when it was retired already. A rejected version stays rejected (409)."""
    now = datetime.now(UTC)
    async with state.db.platform_tx() as s:
        await _lock(s, tool_id)
        row: ToolVersion | None = await s.scalar(
            select(ToolVersion)
            .where(ToolVersion.tool_id == tool_id, ToolVersion.version == version)
            .with_for_update()
        )
        if row is None:
            raise not_found()
        if row.status == "retired":
            return version_out(row), False
        if row.status not in RETIRABLE:
            raise conflict(
                f"{tool_id} {version} was rejected: it never ran, and stays rejected.",
                slug="version-rejected",
            )
        was = row.status
        row.status, row.retired_at = "retired", now
        await s.flush()
        tool = await s.get(Tool, tool_id, with_for_update=True)
        if tool is not None:
            tool.latest_version, tool.updated_at = await latest_published(s, tool_id), now
        await audit.emit(
            s,
            actor=ctx.actor,
            action=VERSION_RETIRED_ACTION,
            org_id=None,
            target_type="tool_version",
            target_id=f"{tool_id}@{version}",
            details={"tool_id": tool_id, "version": version, "was": was},
        )
        return version_out(row), True


async def _version_for_update(s: Any, tool_id: str, version: str) -> ToolVersion:
    row: ToolVersion | None = await s.scalar(
        select(ToolVersion)
        .where(ToolVersion.tool_id == tool_id, ToolVersion.version == version)
        .with_for_update()
    )
    if row is None:
        raise not_found()
    return row


async def publish_version(
    state: AppState, ctx: StaffContext, tool_id: str, version: str
) -> tuple[VersionOut, bool]:
    """Publishes an imported version whose contract test passed (ADR-0112 §1); ``False`` when it was published
    already. A rejected or retired version is never published (409), nor one without a passed report."""
    now = datetime.now(UTC)
    async with state.db.platform_tx() as s:
        await _lock(s, tool_id)
        row = await _version_for_update(s, tool_id, version)
        if row.status == "published":
            return version_out(row), False
        if row.status != "imported":
            raise conflict(
                f"{tool_id} {version} is {row.status}: only an imported version is published.",
                slug=f"version-{row.status}",
            )
        report = row.contract_test or {}
        if report.get("passed") is not True:
            raise conflict(
                f"{tool_id} {version} has no passed contract test: it is published once its test passes.",
                slug="contract-test-not-passed",
            )
        row.status, row.published_at = "published", now
        await s.flush()
        tool = await s.get(Tool, tool_id, with_for_update=True)
        if tool is not None:  # an imported version's tool is active: retiring a tool retires its versions
            tool.latest_version, tool.updated_at = await latest_published(s, tool_id), now
        await audit.emit(
            s,
            actor=ctx.actor,
            action=PUBLISHED_ACTION,
            org_id=None,
            target_type="tool_version",
            target_id=f"{tool_id}@{version}",
            details={
                "tool_id": tool_id,
                "version": version,
                "digest": row.image_digest,
                "suite_version": report.get("suite_version"),
            },
        )
        return version_out(row), True


async def start_contract_test(
    state: AppState, ctx: StaffContext, tool_id: str, version: str
) -> ContractTestOut:
    """Starts the version's contract test again (ADR-0112 §2), under an ID of its own; audited once started. A rejected
    or retired version is never tested again (409); 503 when Temporal cannot be reached."""
    async with state.db.platform_tx() as s:
        status = await s.scalar(
            select(ToolVersion.status).where(ToolVersion.tool_id == tool_id, ToolVersion.version == version)
        )
    if status is None:
        raise not_found()
    if status not in TESTABLE:
        raise conflict(
            f"{tool_id} {version} is {status}: it is never tested again.", slug=f"version-{status}"
        )
    again = uuid.uuid4().hex[:12]
    if not await run_contract_test(state.workflows, tool_id, version, again):
        raise ProblemError(
            503,
            slug="workflows-unavailable",
            detail="The contract test could not be started. Try again later.",
        )
    async with state.db.platform_tx() as s:
        await audit.emit(
            s,
            actor=ctx.actor,
            action=TEST_REQUESTED_ACTION,
            org_id=None,
            target_type="tool_version",
            target_id=f"{tool_id}@{version}",
            details={"tool_id": tool_id, "version": version, "status": status},
        )
    return ContractTestOut(
        tool_id=tool_id, version=version, workflow_id=contract_test_id(tool_id, version, again)
    )


def _tool_row(tool: Tool, versions: list[ToolVersion]) -> dict[str, Any]:
    newest = max(versions, key=lambda v: semver_key(v.version), default=None)
    return {
        "id": tool.id,
        "name": tool.name,
        "category": tool.category,
        "kind": newest.manifest.get("kind") if newest else None,
        "status": tool.status,
        "latest_version": tool.latest_version,
        "newest_version": newest.version if newest else None,
        "version_count": len(versions),
        "created_at": tool.created_at,
        "updated_at": tool.updated_at,
    }


async def list_tools(state: AppState) -> ToolList:
    async with state.db.platform_tx() as s:
        tools = (await s.scalars(select(Tool).order_by(Tool.id))).all()
        versions = (await s.scalars(select(ToolVersion))).all()
    by_tool: dict[str, list[ToolVersion]] = {}
    for v in versions:
        by_tool.setdefault(v.tool_id, []).append(v)
    return ToolList(items=[ToolRow(**_tool_row(t, by_tool.get(t.id, []))) for t in tools])


async def tool_detail(state: AppState, tool_id: str) -> ToolDetail:
    async with state.db.platform_tx() as s:
        tool = await s.get(Tool, tool_id)
        if tool is None:
            raise not_found()
        versions = list((await s.scalars(select(ToolVersion).where(ToolVersion.tool_id == tool_id))).all())
    versions.sort(key=lambda v: semver_key(v.version), reverse=True)
    return ToolDetail(**_tool_row(tool, versions), versions=[VersionRow(**_version_row(v)) for v in versions])


async def retire_tool(state: AppState, ctx: StaffContext, tool_id: str) -> tuple[ToolDetail, bool]:
    """Retires a tool and every version that could run; ``False`` when it was retired already."""
    now = datetime.now(UTC)
    async with state.db.platform_tx() as s:
        await _lock(s, tool_id)
        tool = await s.get(Tool, tool_id, with_for_update=True)
        if tool is None:
            raise not_found()
        versions = list(
            (
                await s.scalars(select(ToolVersion).where(ToolVersion.tool_id == tool_id).with_for_update())
            ).all()
        )
        changed = tool.status != "retired"
        if changed:
            retired = 0
            for v in versions:
                if v.status in RETIRABLE:
                    v.status, v.retired_at, retired = "retired", now, retired + 1
            tool.status, tool.latest_version, tool.updated_at = "retired", None, now
            await s.flush()
            await audit.emit(
                s,
                actor=ctx.actor,
                action=TOOL_RETIRED_ACTION,
                org_id=None,
                target_type="tool",
                target_id=tool_id,
                details={"tool_id": tool_id, "versions_retired": retired},
            )
        versions.sort(key=lambda v: semver_key(v.version), reverse=True)
        detail = ToolDetail(
            **_tool_row(tool, versions), versions=[VersionRow(**_version_row(v)) for v in versions]
        )
    return detail, changed


async def version_detail(state: AppState, tool_id: str, version: str) -> VersionOut:
    async with state.db.platform_tx() as s:
        found: ToolVersion | None = await s.scalar(
            select(ToolVersion).where(ToolVersion.tool_id == tool_id, ToolVersion.version == version)
        )
    if found is None:
        raise not_found()
    return version_out(found)
