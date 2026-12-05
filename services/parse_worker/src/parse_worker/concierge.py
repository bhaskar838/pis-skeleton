"""Concierge cases the ingest pipeline opens (P1-T8b): files in a format nobody can read yet.

Spec §5.7: an unknown format is "stored in landing, flagged ``UNSUPPORTED_FORMAT``, sent to the concierge queue;
never silently dropped". ``ingest.finish`` calls :func:`record_unsupported` in the transaction that writes the
upload's final state, so a retried finish never counts a file twice.

Cases are grouped: while a case is open, every further file of the same format from the same organisation joins it,
so DCS staff (M-08) see "pst: 37 files in 12 uploads" rather than 12 cases. A resolved or closed case is never
reopened; the next file opens a new one. Two finishes racing for the same new format may open two cases, which staff
can merge. The payload holds IDs, the format and counts, never file names (the upload row keeps those).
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
from parse_worker.contracts import UNSUPPORTED_FORMAT, FinishInput

KIND_UNSUPPORTED = "unsupported_format"
OPEN = ("open", "in_progress", "waiting_tenant")
RECENT = 50  # uploads listed in a case's payload, newest first; the counts keep the totals


def unsupported_files(fin: FinishInput) -> dict[str, int]:
    """Formats in this upload that no parser reads yet, with file counts: the upload itself, or members of its
    archive (``ArchiveOutcome.unsupported``). Format names come from the sniffer's own table, never from the file."""
    archive = fin.stats.get("archive") or {}
    found: dict[str, int] = {}
    for fmt, count in (archive.get("unsupported") or {}).items():
        if isinstance(fmt, str) and isinstance(count, int) and not isinstance(count, bool) and count > 0:
            found[fmt] = count
    if not found and fin.outcome == "quarantined" and fin.reason == UNSUPPORTED_FORMAT:
        fmt = (fin.stats.get("sniff") or {}).get("format")
        found[fmt if isinstance(fmt, str) and fmt else "unknown"] = 1
    return found


async def record_unsupported(
    s: AsyncSession, upload: Upload, formats: dict[str, int], actor: Actor, now: datetime
) -> list[uuid.UUID]:
    """Open a case per format, or add the files to the organisation's open case for it; returns the case IDs."""
    cases: list[uuid.UUID] = []
    for fmt, files in sorted(formats.items()):
        entry = {"upload_id": str(upload.id), "sync_run_id": str(upload.sync_run_id), "files": files}
        case = (
            await s.execute(
                select(ConciergeCase)
                .where(
                    ConciergeCase.org_id == upload.org_id,
                    ConciergeCase.kind == KIND_UNSUPPORTED,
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
                kind=KIND_UNSUPPORTED,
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
                details={"kind": KIND_UNSUPPORTED, "format": fmt, "upload_id": str(upload.id)},
            )
        else:
            payload: dict[str, Any] = dict(case.payload)
            payload["files"] = int(payload.get("files", 0)) + files
            payload["uploads"] = int(payload.get("uploads", 0)) + 1
            payload["recent"] = [entry, *list(payload.get("recent", []))][:RECENT]
            case.payload, case.updated_at = payload, now
        cases.append(case.id)
    return cases
