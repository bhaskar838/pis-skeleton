"""Concierge cases the ingest pipeline opens: files nobody can read automatically yet.

- ``unsupported_format`` (P1-T8b): spec §5.7, an unknown format is "stored in landing, flagged
  ``UNSUPPORTED_FORMAT``, sent to the concierge queue; never silently dropped".
- ``database_too_large`` (P1-T5b, ADR-0035): a SQL Server backup bigger than SQL Server Express restores (50 GB),
  or than the restore sandbox's disk holds, quarantined ``DATABASE_TOO_LARGE`` (plan D5: "larger backups go to the
  concierge queue").

``ingest.finish`` calls :func:`record_cases` for each kind in the transaction that writes the upload's final state,
so a retried finish never counts a file twice.

Cases are grouped: while a case is open, every further file of the same kind and format from the same organisation
joins it, so DCS staff (M-08) see "pst: 37 files in 12 uploads" rather than 12 cases. A resolved or closed case is
never reopened; the next file opens a new one. Two finishes racing for the same new format may open two cases,
which staff can merge. The payload holds IDs, the format and counts, never file names (the upload row keeps those).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_api import audit
from control_api.audit import Actor
from control_api.models import ConciergeCase, Upload
from dcs_common.ids import uuid7
from parse_worker.contracts import DATABASE_TOO_LARGE, UNSUPPORTED_FORMAT, FinishInput

KIND_UNSUPPORTED = "unsupported_format"
KIND_TOO_LARGE = "database_too_large"
# Each kind: the reason code that quarantines a file, and the archive outcome's per-format count of such members.
KINDS = {
    KIND_UNSUPPORTED: (UNSUPPORTED_FORMAT, "unsupported"),
    KIND_TOO_LARGE: (DATABASE_TOO_LARGE, "too_large"),
}
OPEN = ("open", "in_progress", "waiting_tenant")
RECENT = 50  # uploads listed in a case's payload, newest first; the counts keep the totals


def concierge_files(fin: FinishInput) -> dict[str, dict[str, int]]:
    """Concierge work in this upload, by kind, then format, with file counts: the upload itself, or members of its
    archive (``ArchiveOutcome.unsupported`` / ``too_large``). Format names come from the sniffer's own table, never
    from the file."""
    archive = fin.stats.get("archive") or {}
    found: dict[str, dict[str, int]] = {}
    for kind, (reason, counted) in KINDS.items():
        formats: dict[str, int] = {}
        for fmt, count in (archive.get(counted) or {}).items():
            if isinstance(fmt, str) and isinstance(count, int) and not isinstance(count, bool) and count > 0:
                formats[fmt] = count
        if not formats and fin.outcome == "quarantined" and fin.reason == reason:
            fmt = (fin.stats.get("sniff") or {}).get("format")
            formats[fmt if isinstance(fmt, str) and fmt else "unknown"] = 1
        if formats:
            found[kind] = formats
    return found


def unsupported_files(fin: FinishInput) -> dict[str, int]:
    """Formats in this upload that no parser reads yet, with file counts (``concierge_files``' first kind)."""
    return concierge_files(fin).get(KIND_UNSUPPORTED, {})


async def record_cases(
    s: AsyncSession, upload: Upload, kind: str, formats: dict[str, int], actor: Actor, now: datetime
) -> list[uuid.UUID]:
    """Open a case of ``kind`` per format, or add the files to the organisation's open case for it; returns the
    case IDs."""
    cases: list[uuid.UUID] = []
    for fmt, files in sorted(formats.items()):
        entry = {"upload_id": str(upload.id), "sync_run_id": str(upload.sync_run_id), "files": files}
        case = (
            await s.execute(
                select(ConciergeCase)
                .where(
                    ConciergeCase.org_id == upload.org_id,
                    ConciergeCase.kind == kind,
                    ConciergeCase.status.in_(OPEN),
                    ConciergeCase.payload["format"].astext == fmt,
                )
                .order_by(ConciergeCase.created_at)
                .limit(1)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if case is None:
            case = ConciergeCase(
                id=uuid7(),
                org_id=upload.org_id,
                source_id=upload.source_id,
                kind=kind,
                status="open",
                payload={"format": fmt, "files": files, "uploads": 1, "recent": [entry]},
            )
            s.add(case)
            await audit.emit(
                s,
                actor=actor,
                action="concierge.case_opened",
                org_id=upload.org_id,
                target_type="concierge_case",
                target_id=str(case.id),
                details={"kind": kind, "format": fmt, "upload_id": str(upload.id)},
            )
        else:
            payload: dict[str, Any] = dict(case.payload)
            payload["files"] = int(payload.get("files", 0)) + files
            payload["uploads"] = int(payload.get("uploads", 0)) + 1
            payload["recent"] = [entry, *list(payload.get("recent", []))][:RECENT]
            case.payload, case.updated_at = payload, now
        cases.append(case.id)
    return cases
