"""Archive members handed to other queues' workers (P1-T7f, ADR-0031; P1-T5a, ADR-0034).

``ingest.archive`` runs beside the main sandbox; documents and images are parsed by the parse-docs workers and SQL
dumps restored by the restore workers, each in another container. A member routed there is written to the tenant's
transient ``handover/`` area, with the archive's state, and ``ingest.archive_documents`` reads both on each queue's
worker in turn, rewriting the state while members still wait on a later queue::

    tenants/<tid>/handover/<upload id>/m000012       one member's bytes (its number, never its name)
    tenants/<tid>/handover/<upload id>/archive.json  the archive's state: members, stored datasets, handed members

The objects carry the tenant's KMS key, IDs only in their metadata and the ``dcs-transient=handover`` tag, but never
Object Lock: the archive itself is the locked original in ``landing/``. ``ingest.finish`` deletes every version of the
upload's prefix whatever the outcome; the bucket's lifecycle rule expires tagged leftovers of a run that never
finished.

The state is a parse report (``bronze_store``) whose ``archive`` section also holds ``scan_limits`` and ``handover``,
and it is read back as strictly: a handed member's key must be this upload's, its number one of the archive's
members, and every member still waiting must be listed. Members an earlier queue finished stay listed (they count as
handed) with their outcome in the member list.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

from control_api.infra.objectstore import tenant_prefix
from dcs_contracts.workflows import IngestFileInput
from parse_worker.bronze_store import (
    SHA_KEY,
    BronzeOutputError,
    StoredDataset,
    parse_report,
    read_report,
    root_datasets,
    stored_sha,
)
from parse_worker.contracts import ARCHIVE, PARSE_DOCS_TASK_QUEUE, SniffResult

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

STATE = "archive.json"
TAGGING = "dcs-transient=handover"
HANDED = "handed"  # a member's outcome while it waits on another queue
_LOCK_ARGS = ("ObjectLockMode", "ObjectLockRetainUntilDate", "ObjectLockLegalHoldStatus")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SNIFF_FIELDS = {f.name for f in fields(SniffResult)}


def handover_prefix(tenant_id: str, upload_id: str) -> str:
    return f"{tenant_prefix(tenant_id)}handover/{upload_id}/"


def member_key(tenant_id: str, upload_id: str, n: int) -> str:
    return f"{handover_prefix(tenant_id, upload_id)}m{n:06d}"


def state_key(tenant_id: str, upload_id: str) -> str:
    return handover_prefix(tenant_id, upload_id) + STATE


def transient_args(extra: Mapping[str, Any]) -> dict[str, Any]:
    """The upload's put arguments (tenant key, ID metadata) without Object Lock, tagged for the lifecycle rule."""
    args = {k: v for k, v in extra.items() if k not in _LOCK_ARGS}
    args["Tagging"] = TAGGING
    return args


@dataclass(frozen=True)
class Handed:
    """A member waiting on another queue: everything its parser needs, and no name. States written before
    ``queue`` (ADR-0034) handed members to ``parse-docs`` only."""

    n: int
    key: str
    parser: str
    size: int
    sha256: str
    sniff: SniffResult
    queue: str = PARSE_DOCS_TASK_QUEUE


@dataclass
class ArchiveState:
    """What ``ingest.archive`` leaves for ``ingest.archive_documents``."""

    summary: dict[str, Any]  # the report's ``archive`` section: counts and every member
    stored: list[StoredDataset]  # the datasets already in Bronze, in batch order
    scan_limits: list[str]
    handed: list[Handed]

    @property
    def members(self) -> list[dict[str, Any]]:
        members: list[dict[str, Any]] = self.summary["members"]
        return members

    @property
    def queues(self) -> list[str]:
        """The queues members still wait on, in the archive's order."""
        return list(dict.fromkeys(h.queue for h in self.handed))


def put_member(
    s3: S3Client, bucket: str, local: Path, key: str, sha256: str, extra: Mapping[str, Any]
) -> bool:
    """Write one member unless the same bytes are already there (an activity retry). Blocking."""
    if stored_sha(s3, bucket, key) == sha256:
        return False
    args = transient_args(extra)
    args["Metadata"] = {**args.get("Metadata", {}), SHA_KEY: sha256}
    s3.upload_file(str(local), bucket, key, ExtraArgs=args)
    return True


def state_bytes(
    up: IngestFileInput,
    stored: list[StoredDataset],
    summary: dict[str, Any],
    scan_limits: list[str],
    handed: list[Handed],
) -> bytes:
    archive = {**summary, "scan_limits": scan_limits, "handover": [asdict(h) for h in handed]}
    return parse_report(up.sync_run_id, up.upload_id, ARCHIVE, stored, archive)


def read_state(s3: S3Client, bucket: str, key: str, up: IngestFileInput) -> ArchiveState:
    """Read the state back and check it. Blocking. Raises ``BronzeOutputError`` when it does not fit the upload."""
    report = read_report(s3, bucket, key)
    if (report.batch_id, report.upload_id, report.parser) != (up.sync_run_id, up.upload_id, ARCHIVE):
        raise BronzeOutputError("the archive state belongs to another upload")
    try:
        summary = dict(report.archive or {})
        limits = summary.pop("scan_limits")
        items = summary.pop("handover")
        members = summary["members"]
        if not isinstance(limits, list) or not all(isinstance(x, str) for x in limits):
            raise TypeError("scan_limits")
        if not isinstance(members, list) or not all(_member_ok(m) for m in members):
            raise TypeError("members")
        if len({m["n"] for m in members}) != len(members):
            raise ValueError("members")
        outcomes = {m["n"]: m["outcome"] for m in members}
        waiting = [m["n"] for m in members if m["outcome"] == HANDED]
        if not isinstance(items, list) or not items:
            raise TypeError("handover")
        handed = [_handed(item, up) for item in items]
        numbers = [h.n for h in handed]
        if numbers != sorted(set(numbers)) or any(n not in outcomes for n in numbers):
            raise ValueError("handover")  # this archive's members, each once, in its order
        if [n for n in numbers if outcomes[n] == HANDED] != waiting:
            raise ValueError("handover")  # every member still waiting is listed (earlier queues' are done)
        for name in ("entries", "expanded_bytes", "depth", "links", "damaged"):
            if not isinstance(summary[name], int):
                raise TypeError(name)
        if "root" in summary:
            root_datasets(summary)
    except (KeyError, TypeError, ValueError) as exc:
        raise BronzeOutputError(f"malformed archive state ({type(exc).__name__})") from None
    return ArchiveState(summary, report.datasets, limits, handed)


def _member_ok(m: Any) -> bool:
    return (
        isinstance(m, dict)
        and isinstance(m.get("n"), int)
        and isinstance(m.get("path"), str)
        and isinstance(m.get("outcome"), str)
        and isinstance(m.get("reason"), str | None)
        and isinstance(m.get("format"), str | None)
    )


_HANDED_FIELDS = {f.name for f in fields(Handed)}


def _handed(item: Any, up: IngestFileInput) -> Handed:
    if not isinstance(item, dict) or set(item) not in (_HANDED_FIELDS, _HANDED_FIELDS - {"queue"}):
        raise TypeError("handover item")
    queue = item.get("queue", PARSE_DOCS_TASK_QUEUE)
    if not isinstance(queue, str) or not queue:
        raise TypeError("handover queue")
    n, key, parser, size, sha256, sniff = (
        item["n"],
        item["key"],
        item["parser"],
        item["size"],
        item["sha256"],
        item["sniff"],
    )
    if not isinstance(n, int) or key != member_key(up.tenant_id, up.upload_id, n):
        raise ValueError("handover key")  # never another upload's object, nor another tenant's
    if not isinstance(parser, str) or not isinstance(size, int) or size < 0:
        raise TypeError("handover item")
    if not isinstance(sha256, str) or not _SHA256.match(sha256):
        raise TypeError("handover sha256")
    if not isinstance(sniff, dict) or not set(sniff) <= _SNIFF_FIELDS:
        raise TypeError("handover sniff")
    found = SniffResult(**sniff)
    if not (
        isinstance(found.format, str)
        and isinstance(found.mime, str)
        and isinstance(found.extension, str | None)
        and isinstance(found.encoding, str | None)
        and isinstance(found.flags, list)
        and all(isinstance(flag, str) for flag in found.flags)
    ):
        raise TypeError("handover sniff")
    return Handed(n, key, parser, size, sha256, found, queue)


def purge(s3: S3Client, bucket: str, prefix: str) -> int:
    """Delete every version under ``prefix``. Blocking. Returns how many versions and markers went."""
    count = 0
    for page in s3.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=prefix):
        versions = [*page.get("Versions", []), *page.get("DeleteMarkers", [])]
        objects = [{"Key": v["Key"], "VersionId": v["VersionId"]} for v in versions]
        for i in range(0, len(objects), 1000):
            s3.delete_objects(Bucket=bucket, Delete={"Objects": objects[i : i + 1000]})  # type: ignore[typeddict-item]
        count += len(objects)
    return count
