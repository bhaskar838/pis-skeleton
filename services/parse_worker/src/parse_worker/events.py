"""Live ingest status for the customer's upload centre (S-05), via realtime-gw (Redis pub/sub, org channel).

Best effort: the database is the source of truth, events only spare the browser from polling. Payloads hold IDs,
states and reason codes, never file names or content.
"""

from __future__ import annotations

from control_api.realtime import Publisher, org_channel
from dcs_contracts.workflows import IngestFileInput

EVENT_TYPE = "ingest.status"


async def publish_status(
    publisher: Publisher | None, inp: IngestFileInput, status: str, step: str, *, reason: str | None = None
) -> None:
    if publisher is None:
        return
    await publisher.publish(
        org_channel(inp.tenant_id),
        {
            "type": EVENT_TYPE,
            "upload_id": inp.upload_id,
            "sync_run_id": inp.sync_run_id,
            "source_id": inp.source_id,
            "status": status,
            "step": step,
            "reason": reason,
        },
    )
