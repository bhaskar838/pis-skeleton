"""One attempt's batch (ADR-0117 §3, ADR-0126): each stream stored and checkpointed as it is read, those an earlier
attempt stored taken over, and the Ingestion Manifest that names them all. What reads a source itself
(``acquire.extract``) and what reads a paired machine's answer about its tables (``acquire.bridge_extract``, ADR-0178)
write their batches here."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from botocore.exceptions import ClientError

from acquire_worker.checkpoints import Checkpoint, CheckpointError
from acquire_worker.checkpoints import from_json as checkpoint_from_json
from acquire_worker.checkpoints import to_json as checkpoint_to_json
from acquire_worker.contracts import StreamOutcome
from acquire_worker.storage import checkpoint_key, get_bytes, manifest_key, put_bytes, store_stream
from acquire_worker.sync import Progress, StreamRead
from dcs_connector_sdk.manifest import StoredTable
from dcs_connector_sdk.state import StreamState
from dcs_contracts.manifest import Manifest, Producer, manifest_bytes
from dcs_contracts.workflows import SyncSourceInput

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

log = logging.getLogger(__name__)

PRODUCER = "acquire-worker"
BATCH_NAMESPACE = uuid.UUID("0b8f5a52-6c55-4a7e-9a8e-5b3c3d6f1e17")  # batch IDs: uuid5(run, attempt)


def batch_id_for(sync_run_id: str, attempt: int) -> str:
    return str(uuid.uuid5(BATCH_NAMESPACE, f"{sync_run_id}:{attempt}"))


def earlier_batches(sync_run_id: str, attempt: int) -> set[str]:
    return {batch_id_for(sync_run_id, n) for n in range(1, attempt)}


def producer_version() -> str:
    from importlib import metadata

    return metadata.version("dcs-acquire-worker")


@dataclass
class Batch:
    """Blocking (boto3): its methods run in the reading's thread, or in one of their own."""

    s3: S3Client
    bucket: str
    sync: SyncSourceInput
    id: str
    extra: Mapping[str, Any]  # what every object is written with (``storage.put_args``)
    progress: Progress = field(default_factory=Progress)
    kept: dict[str, tuple[str, Checkpoint]] = field(default_factory=dict)  # stream → its batch and checkpoint

    def resume(self, done: Mapping[str, str]) -> None:
        """Takes over the streams an earlier attempt finished (stream → its batch); one whose checkpoint cannot be read
        is left out, and its stream is read again."""
        sync = self.sync
        for stream, batch in done.items():
            key_name = checkpoint_key(sync.tenant_id, sync.source_id, batch, stream)
            try:
                doc = json.loads(get_bytes(self.s3, self.bucket, key_name))
                checkpoint = checkpoint_from_json(
                    doc,
                    bucket=self.bucket,
                    tenant_id=sync.tenant_id,
                    source_id=sync.source_id,
                    batch_id=batch,
                    sync_run_id=sync.sync_run_id,
                    stream=stream,
                )
            except (ClientError, ValueError, CheckpointError):
                log.warning("a checkpoint was not resumed", extra={"stream": stream, "batch_id": batch})
                continue
            self.kept[stream] = (batch, checkpoint)
        self.progress.batch_id = self.id
        self.progress.done.update({stream: batch for stream, (batch, _) in self.kept.items()})

    def keep(self, read: StreamRead) -> None:
        """In the reading thread, once a stream is read: store it, checkpoint it, say so in the heartbeats."""
        sync, stream = self.sync, read.outcome.stream
        tables = store_stream(
            self.s3,
            self.bucket,
            read,
            tenant_id=sync.tenant_id,
            source_id=sync.source_id,
            batch_id=self.id,
            extra=self.extra,
        )
        checkpoint = Checkpoint(read.outcome, read.state, tables)
        self.kept[stream] = (self.id, checkpoint)
        if not tables:
            # nothing stored (an empty stream): no checkpoint, which would outlive a batch no manifest names when
            # nothing else is new; a retry reads it again
            return
        doc = checkpoint_to_json(
            checkpoint,
            tenant_id=sync.tenant_id,
            source_id=sync.source_id,
            batch_id=self.id,
            sync_run_id=sync.sync_run_id,
        )
        key_name = checkpoint_key(sync.tenant_id, sync.source_id, self.id, stream)
        put_bytes(self.s3, self.bucket, key_name, json.dumps(doc).encode(), self.extra)
        self.progress.done[stream] = self.id

    def outcomes(self, chosen: Sequence[str], reads: Sequence[StreamRead]) -> list[StreamOutcome]:
        """Each chosen stream's: as it was kept, by this attempt or one before, or as it failed now."""
        failed = {r.outcome.stream: r.outcome for r in reads if r.outcome.status == "failed"}
        return [self.kept[name][1].outcome if name in self.kept else failed[name] for name in chosen]

    def finished(self, chosen: Sequence[str]) -> list[Checkpoint]:
        return [self.kept[name][1] for name in chosen if name in self.kept]

    def write(self, made: Callable[[Producer], Manifest], workflow_id: str) -> str:
        """The manifest ``made`` for this producer, stored under the batch's key. Raises what ``made`` does."""
        producer: Producer = {
            "service": PRODUCER,
            "version": producer_version(),
            "workflow_id": workflow_id,
        }
        data = manifest_bytes(made(producer))
        key_name = manifest_key(self.sync.tenant_id, self.sync.source_id, self.id)
        put_bytes(self.s3, self.bucket, key_name, data, self.extra)
        return key_name


def tables_of(finished: Sequence[Checkpoint]) -> list[StoredTable]:
    return [table for checkpoint in finished for table in checkpoint.tables]


def states_of(finished: Sequence[Checkpoint]) -> dict[str, StreamState]:
    return {c.outcome.stream: c.state for c in finished if c.state is not None}
