"""Which consent an ingestion ran under (O-04, ADR-0038), for the channel workers' manifests.

A module of its own so a worker reads it without the API's routes and state (``control_api.consent`` serves O-04).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Final

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_api.models import ConsentRecord

DATA_PROCESSING: Final = "data_processing"


async def record_at(
    session: AsyncSession, org_id: uuid.UUID, source_id: uuid.UUID, at: datetime
) -> uuid.UUID | None:
    """The ``data_processing`` record in force at ``at`` (the source's own first, then the organisation's): what an
    ingestion that began then ran under. A fixed instant, so a retried manifest names the same record."""
    rows = await session.execute(
        select(ConsentRecord.id, ConsentRecord.source_id)
        .where(
            ConsentRecord.org_id == org_id,
            ConsentRecord.purpose == DATA_PROCESSING,
            or_(ConsentRecord.source_id.is_(None), ConsentRecord.source_id == source_id),
            ConsentRecord.granted_at <= at,
            or_(ConsentRecord.revoked_at.is_(None), ConsentRecord.revoked_at > at),
        )
        .order_by(ConsentRecord.source_id.is_(None), ConsentRecord.granted_at.desc())
        .limit(1)
    )
    row = rows.first()
    return None if row is None else row[0]
