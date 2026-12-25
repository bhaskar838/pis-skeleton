"""The Bridge Agent's releases and how far each is rolled out (P5-T4c, plan D7, ADR-0169), for DCS staff.

* ``POST /v1/admin/bridge/releases`` (``platform:bridge:write``): a release that ``scripts/bridge_release.py`` made: its
  manifest, the signature over those exact bytes and the key's ID. Only one signed with a key of this deployment's
  ``bridge_update_keys`` is taken (no key set: none is), and only a manifest the contract allows. It is offered to
  no machine yet: its rollout begins at 0%. A version never changes; the same release again answers the same row.
* ``PATCH /v1/admin/bridge/releases/{version}`` (``platform:bridge:write``): how many machines in a hundred are offered
  it, and whether its rollout goes on (``active``), stands still (``paused``) or has ended for good (``withdrawn``).
  Every change is audited. The relay reads the table each minute (``wheels``' policy interval): a machine that was
  offered a release whose rollout stops, and has not changed over yet, does not any more.
* ``GET /v1/admin/bridge/releases`` (``platform:bridge:read``): every release, the newest first, with how many machines
  run it and how the others stand with it, as counts alone: no organisation, no machine.
* ``GET /v1/bridge/installers`` (``sources:read``; ADR-0181): what S-07 has an owner download: the installers of the
  newest release that is offered to everyone. One still being tried on a few machines is not what a new one begins with.

Nothing here reaches a machine: the relay offers a release and the agent alone judges it, with the keys built into it. A
machine that runs a release keeps it when the rollout stops; going back is a new release with a higher version
(ADR-0169 §6).
"""

from __future__ import annotations

import base64
import hashlib
from collections import defaultdict
from datetime import UTC, datetime
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, WithJsonSchema
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_api import audit
from control_api.concierge import staff_name
from control_api.deps import StaffContext
from control_api.models import BridgeAgent, BridgeRelease
from control_api.release_keys import Keys, parse_keys, signed
from control_api.schemas import BridgeInstallersOut
from control_api.state import AppState
from dcs_common.problem import ProblemError, conflict, not_found
from dcs_contracts.bridge import releases
from dcs_contracts.bridge.v1 import bridge_pb2 as pb

IMPORTED: Final = "bridge.release_imported"
CHANGED: Final = "bridge.release_changed"
MAX_MANIFEST: Final = 64 << 10
DOWNLOADS: Final = "wheels.bridge_downloads_url"
VERSION_PATTERN: Final = rf"^{releases.VERSION.pattern}$"

Status = Literal["active", "paused", "withdrawn"]


def _decoded(text: Any) -> bytes:
    if not isinstance(text, str):
        raise ValueError("not base64")
    return base64.b64decode(text, validate=True)


def _base64(about: str) -> WithJsonSchema:
    return WithJsonSchema({"type": "string", "contentEncoding": "base64", "description": about})


class ReleaseIn(BaseModel):
    """``release.json``, as ``scripts/bridge_release.py`` writes it."""

    model_config = ConfigDict(extra="forbid")
    manifest: Annotated[
        bytes,
        BeforeValidator(_decoded),
        Field(min_length=1, max_length=MAX_MANIFEST),
        _base64("A ReleaseManifest: the exact bytes that were signed"),
    ]
    signature: Annotated[
        bytes,
        BeforeValidator(_decoded),
        Field(min_length=1, max_length=256),
        _base64("ECDSA P-256 over the manifest's SHA-256, DER"),
    ]
    key_id: str = Field(pattern=r"^[a-z0-9-]{1,32}$")


class ReleasePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rollout_percent: int | None = Field(
        default=None, ge=0, le=100, description="Offered to so many machines in a hundred"
    )
    status: Status | None = Field(default=None, description="withdrawn is for good")


class ReleaseFileOut(BaseModel):
    os: str
    architecture: str
    sha256: str
    size_bytes: int


class ReleaseInstallerOut(ReleaseFileOut):
    name: str
    kind: Literal["msi", "deb", "rpm"]


class ReleaseOut(BaseModel):
    version: str
    replaces_from: str = Field(description="The oldest version it may replace")
    released_at: datetime
    key_id: str
    status: Status
    rollout_percent: int
    files: list[ReleaseFileOut]
    installers: list[ReleaseInstallerOut] = Field(description="None: S-07 never offers this release")
    imported_by: str
    imported_at: datetime
    changed_at: datetime
    running: int = Field(description="Paired machines whose agent is this version")
    standing: dict[str, int] = Field(
        description="Paired machines on another version, by how they last stood with this release: waiting, "
        "rolled_back, refused_signature, refused_hash, refused_downgrade, download_failed"
    )


class ReleaseList(BaseModel):
    releases: list[ReleaseOut]


class ReleaseImported(ReleaseOut):
    created: bool = Field(description="False: this release was here already")


def _keys(state: AppState) -> Keys:
    keys = parse_keys(state.settings.bridge_update_keys)
    if not keys:
        raise ProblemError(
            503,
            slug="bridge-releases-unavailable",
            detail="This deployment has no key for the Bridge's releases, so none is taken (DCS_BRIDGE_UPDATE_KEYS).",
        )
    return keys


def _out(row: BridgeRelease, running: int, standing: dict[str, int]) -> dict[str, Any]:
    manifest = releases.read(row.manifest)
    return {
        "version": row.version,
        "replaces_from": manifest.replaces_from,
        "released_at": manifest.released_at.ToDatetime(UTC),
        "key_id": row.key_id,
        "status": row.status,
        "rollout_percent": row.rollout_percent,
        "files": [
            {
                "os": os,
                "architecture": architecture,
                "sha256": file.sha256.hex(),
                "size_bytes": file.size_bytes,
            }
            for os, architecture, file in releases.files(manifest)
        ],
        "installers": _installers(manifest),
        "imported_by": row.imported_by,
        "imported_at": row.imported_at,
        "changed_at": row.changed_at,
        "running": running,
        "standing": standing,
    }


def _installers(manifest: pb.ReleaseManifest) -> list[dict[str, Any]]:
    return [
        {
            "name": one.name,
            "kind": kind,
            "os": os,
            "architecture": architecture,
            "sha256": one.sha256.hex(),
            "size_bytes": one.size_bytes,
        }
        for os, architecture, kind, one in releases.installers(manifest)
    ]


async def installers(state: AppState) -> BridgeInstallersOut:
    """The same for every organisation: a release has no owner's data."""
    async with state.db.platform_tx() as s:
        rows = await s.scalars(
            select(BridgeRelease.manifest).where(
                BridgeRelease.status == "active", BridgeRelease.rollout_percent == 100
            )
        )
        offered = [m for m in map(releases.read, rows) if m.installers]
    if not offered:
        return BridgeInstallersOut(version=None, released_at=None, files=[])
    newest = max(offered, key=lambda m: releases.order(m.version))
    base = await state.config.get_str(DOWNLOADS)
    return BridgeInstallersOut.model_validate(
        {
            "version": newest.version,
            "released_at": newest.released_at.ToDatetime(UTC),
            "files": [{**one, "url": f"{base}{one['sha256']}/{one['name']}"} for one in _installers(newest)],
        }
    )


async def _fleet(s: AsyncSession) -> tuple[dict[str, int], dict[str, dict[str, int]]]:
    """How many machines run each version, and how those that do not run a release stand with it."""
    paired = BridgeAgent.status == "active"
    versions = await s.execute(
        select(BridgeAgent.version, func.count()).where(paired).group_by(BridgeAgent.version)
    )
    phases = await s.execute(
        select(BridgeAgent.update_version, BridgeAgent.update_phase, func.count())
        .where(
            paired, BridgeAgent.update_version.isnot(None), BridgeAgent.update_version != BridgeAgent.version
        )
        .group_by(BridgeAgent.update_version, BridgeAgent.update_phase)
    )
    standing: dict[str, dict[str, int]] = defaultdict(dict)
    for version, phase, count in phases.tuples():
        if version is not None and phase is not None:
            standing[version][phase] = count
    return dict(versions.tuples().all()), standing


async def list_releases(state: AppState) -> ReleaseList:
    async with state.db.platform_tx() as s:
        rows = (await s.scalars(select(BridgeRelease))).all()
        running, standing = await _fleet(s)
    rows = sorted(rows, key=lambda row: releases.order(row.version), reverse=True)
    return ReleaseList(
        releases=[
            ReleaseOut(**_out(row, running.get(row.version, 0), standing.get(row.version, {})))
            for row in rows
        ]
    )


async def import_release(state: AppState, ctx: StaffContext, body: ReleaseIn) -> ReleaseImported:
    if not signed(_keys(state), body.key_id, body.manifest, body.signature):
        raise ProblemError(
            422,
            slug="release-not-signed",
            detail="The release is not signed with a key of this deployment.",
        )
    try:
        manifest = releases.read(body.manifest)
    except releases.ReleaseError as err:
        raise ProblemError(
            422, slug="release-not-valid", detail=f"The release is not taken: {err}."
        ) from None
    version, now, created = manifest.version, datetime.now(UTC), False
    async with state.db.platform_tx() as s:
        # one import of a version at a time: the second finds the first's row
        await s.execute(
            select(func.pg_advisory_xact_lock(func.hashtextextended(f"bridge-release:{version}", 0)))
        )
        row = await s.get(BridgeRelease, version)
        if row is None:
            created = True
            row = BridgeRelease(
                version=version,
                manifest=body.manifest,
                signature=body.signature,
                key_id=body.key_id,
                status="active",
                rollout_percent=0,
                imported_by=staff_name(ctx),
                imported_at=now,
                changed_at=now,
            )
            s.add(row)
            await s.flush()
            await audit.emit(
                s,
                actor=ctx.actor,
                action=IMPORTED,
                org_id=None,
                target_type="bridge_release",
                target_id=version,
                details={
                    "manifest_sha256": hashlib.sha256(body.manifest).hexdigest(),
                    "key_id": body.key_id,
                    "files": len(manifest.files),
                },
            )
        elif row.manifest != body.manifest:
            raise conflict(
                f"Release {version} is here already, with other files. A version never changes: give the release a new "
                "one.",
                slug="release-exists",
            )
        running, standing = await _fleet(s)
        return ReleaseImported(
            **_out(row, running.get(version, 0), standing.get(version, {})), created=created
        )


async def change_release(state: AppState, ctx: StaffContext, version: str, body: ReleasePatch) -> ReleaseOut:
    if body.rollout_percent is None and body.status is None:
        raise ProblemError(
            422, slug="nothing-to-change", detail="Send a rollout percentage, a status or both."
        )
    async with state.db.platform_tx() as s:
        row = await s.get(BridgeRelease, version, with_for_update=True)
        if row is None:
            raise not_found("This release is not here.")
        given = {
            "status": row.status if body.status is None else body.status,
            "rollout_percent": row.rollout_percent if body.rollout_percent is None else body.rollout_percent,
        }
        changed = {
            name: {"from": getattr(row, name), "to": value}
            for name, value in given.items()
            if value != getattr(row, name)
        }
        if changed:
            if row.status == "withdrawn":
                raise conflict(
                    f"Release {version} was withdrawn, for good: make a new one.", slug="release-withdrawn"
                )
            if (
                given["status"] == "active"
                and given["rollout_percent"]
                and not signed(_keys(state), row.key_id, row.manifest, row.signature)
            ):
                raise conflict(
                    f"Release {version} was signed with a key this deployment no longer has.",
                    slug="release-key-gone",
                )
            for name, value in given.items():
                setattr(row, name, value)
            row.changed_at = datetime.now(UTC)
            await s.flush()
            await audit.emit(
                s,
                actor=ctx.actor,
                action=CHANGED,
                org_id=None,
                target_type="bridge_release",
                target_id=version,
                details=changed,
            )
        running, standing = await _fleet(s)
        return ReleaseOut(**_out(row, running.get(version, 0), standing.get(version, {})))
