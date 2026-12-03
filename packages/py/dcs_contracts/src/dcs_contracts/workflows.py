"""Workflow names, task queues and inputs that cross service boundaries.

control-api starts these workflows; the worker that owns the queue runs them. Inputs are plain dataclasses of
strings so Temporal's JSON converter carries them unchanged between processes.
"""

from __future__ import annotations

from dataclasses import dataclass

INGEST_FILE_WORKFLOW = "IngestFileWorkflow"
INGEST_TASK_QUEUE = "ingest"


@dataclass(frozen=True)
class IngestFileInput:
    """One received file (``upload`` row) to land, scan, parse and register."""

    upload_id: str
    org_id: str
    tenant_id: str
    source_id: str
    sync_run_id: str
