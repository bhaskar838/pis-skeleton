"""A drive source's sync (P4-T8a, ADR-0147): each picked file's version asked, the changed ones fetched into staging.

A drive connector (``dcs_connector_sdk.drive``) answers ``stat`` and ``download``; this module decides what to fetch:
a file whose version differs from the one fetched last (``sync_state``'s ``files`` stream keeps them, by pick) is
streamed into a temporary file, its SHA-256 counted as it is written, then put in the staging prefix under its upload
ID. Nothing is parsed or kept here: the control worker makes each an upload and the file pipeline takes it from there
(``sources.drive_files``). A file that fails (gone, no longer shared, too large) is counted by its reason and fetched
again next time; the others go ahead.
"""

from __future__ import annotations

import hashlib
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from acquire_worker.contracts import StreamOutcome
from dcs_connector_sdk.drive import STREAM, DriveConnector, Pick
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.types import ResolvedConfig
from dcs_contracts.workflows import DRIVE_CHANNEL, DriveFile, drive_upload_id, handed_over_key

VERSIONS = "versions"  # the key under which ``sync_state``'s ``files`` cursor keeps each pick's version


def pick_key(pick: Pick) -> str:
    """A pick as ``sync_state`` keeps it: its drive, if it has one, and its ID."""
    return f"{pick.drive_id}/{pick.id}" if pick.drive_id else pick.id


def versions_of(cursor: Any) -> dict[str, str]:
    """The versions a ``files`` cursor holds; anything else is nothing fetched yet (every file is fetched again)."""
    if not isinstance(cursor, Mapping):
        return {}
    kept = cursor.get(VERSIONS)
    if not isinstance(kept, Mapping):
        return {}
    return {str(k): str(v) for k, v in kept.items() if isinstance(k, str) and isinstance(v, str)}


def staging_key(prefix: str, tenant_id: str, upload_id: str) -> str:
    return handed_over_key(prefix, DRIVE_CHANNEL, tenant_id, upload_id)


@dataclass
class Fetched:
    files: list[DriveFile] = field(default_factory=list)
    checked: int = 0
    failed: dict[str, int] = field(default_factory=dict)  # reason code -> files

    def outcome(self) -> StreamOutcome:
        if self.files:
            return StreamOutcome(
                STREAM, "read", pages=self.checked, records=len(self.files), logs=dict(self.failed)
            )
        if self.failed and sum(self.failed.values()) == self.checked:
            first = sorted(self.failed)[0]
            return StreamOutcome(STREAM, "failed", pages=self.checked, reason=first, logs=dict(self.failed))
        return StreamOutcome(STREAM, "empty", pages=self.checked, logs=dict(self.failed))


Put = Callable[[str, Path, str], None]  # (staging key, local file, its SHA-256)


def fetch_changed(
    connector: DriveConnector,
    cfg: ResolvedConfig,
    versions: Mapping[str, str],
    *,
    sync_run_id: str,
    tenant_id: str,
    staging_prefix: str,
    max_bytes: int,
    put: Put,
    workdir: Path | None = None,
) -> Fetched:
    """Every pick's version asked; each changed file streamed to a temporary file and ``put`` in staging."""
    out = Fetched()
    for pick in connector.picks(cfg):
        out.checked += 1
        key = pick_key(pick)
        try:
            found = connector.stat(cfg, pick)
            if versions.get(key) == found.version:
                continue  # unchanged since it was fetched
            upload_id = drive_upload_id(sync_run_id, key, found.version)
            target = staging_key(staging_prefix, tenant_id, upload_id)
            with tempfile.NamedTemporaryFile(prefix="drive-", dir=workdir, delete=False) as handle:
                local = Path(handle.name)
                digest, size = hashlib.sha256(), 0
                try:
                    for chunk in connector.download(cfg, found, max_bytes):
                        handle.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
                    handle.close()
                    put(target, local, digest.hexdigest())
                finally:
                    handle.close()
                    local.unlink(missing_ok=True)
        except ConnectorError as exc:
            out.failed[exc.reason] = out.failed.get(exc.reason, 0) + 1
            continue
        out.files.append(DriveFile(upload_id, key, found.name, found.version, size, target, found.media_type))
    return out


def merged_versions(before: Mapping[str, str], files: list[DriveFile]) -> dict[str, Any]:
    """The ``files`` cursor after a hand-over: the versions kept, with the fetched ones replacing theirs."""
    after = dict(before)
    after.update({f.key: f.version for f in files})
    return {VERSIONS: after}
