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


# Registration of a stored Ingestion Manifest into the tenant's raw registry (P1-T11a). Every acquisition channel
# calls it after writing its manifest; the control worker serves this queue because it holds the tenant DB
# credentials, so the channel workers never do.
REGISTRY_TASK_QUEUE = "registry"
REGISTER_BATCH_ACTIVITY = "registry.register_batch"


@dataclass(frozen=True)
class RegisterBatchInput:
    org_id: str
    tenant_id: str
    manifest_key: str  # object key of the manifest, inside the tenant's bronze/ zone


@dataclass(frozen=True)
class RegisterBatchResult:
    batch_id: str
    datasets: int
    committed: bool  # False when an earlier attempt had already committed the batch


# Basic profile of each dataset a batch registered (P1-T11b): row and column counts, nulls, distinct estimates and
# an inferred type per column. Same queue as registration: it writes the tenant DB.
PROFILE_BATCH_ACTIVITY = "registry.profile_batch"


@dataclass(frozen=True)
class ProfileBatchInput:
    org_id: str
    tenant_id: str
    batch_id: str


@dataclass(frozen=True)
class ProfileBatchResult:
    batch_id: str
    profiled: int  # datasets profiled by this call (0 when an earlier attempt had profiled them all)
    sampled: int  # of those, datasets profiled from their first rows only (above the full-scan limit)


# The text of each document a batch registered goes into the tenant's searchable documents store (P1-T7e,
# ADR-0029). Same queue as registration: it writes the tenant DB.
INDEX_DOCUMENTS_ACTIVITY = "registry.index_documents"


@dataclass(frozen=True)
class IndexDocumentsInput:
    org_id: str
    tenant_id: str
    batch_id: str


@dataclass(frozen=True)
class IndexDocumentsResult:
    batch_id: str
    documents: int  # documents indexed by this call (0 when an earlier attempt had indexed them all)
    chunks: int  # text chunks those documents gave
