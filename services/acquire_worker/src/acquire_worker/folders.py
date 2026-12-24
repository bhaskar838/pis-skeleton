"""What DCS asks a paired machine about a folder its owner chose, and when (P5-T5d, ADR-0168): the exports people keep
there (``files``), or the reports older software prints into it (``report_spool``).

The machine knows what is in the folder and what it has sent; DCS knows what arrived. So a job names the last one whose
files DCS has kept, and the machine sends what has changed since, the oldest file first, up to so many files and bytes:
the rest comes with the next sync. A first read, one that starts again (``full_refresh``) and a source moved to another
folder ask for every file: one DCS has already is known by its bytes, and is not read twice.

Each file becomes an upload under its own name, and the file pipeline takes it from there. DCS never learns where the
folder is, nor which folder inside it a file was in. A FoxPro table and its memo file, which the machine sends one after
the other, are packed as one ZIP, for the table's long texts are in the other file.

A source of this kind has no settings: which kinds of file are read, its owner says on their own machine.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from acquire_worker.activities import MAX_UPLOAD_MB, MB
from acquire_worker.bridge import GIB, MAX_GIB, Asking, BridgeBundle, BridgeFile
from dcs_contracts.bridge.v1 import bridge_pb2 as pb
from dcs_contracts.workflows import FOLDER_ADAPTERS

FILES: Final = "wheels.folder_files_per_sync"
TABLE: Final = "dbf"
MEMOS: Final = ("fpt", "dbt")


def _split(name: str) -> tuple[str, str]:
    """A file's name and how it ends, both as a comparison reads them: Windows does not tell capitals apart."""
    stem, _, end = name.rpartition(".")
    return stem.casefold(), end.casefold()


def largest(panel: Mapping[str, int]) -> int:
    """The largest file asked for: no more than an upload or a read may bring, less what packing two files adds."""
    most = min(panel[MAX_UPLOAD_MB] * MB, panel[MAX_GIB] * GIB)
    return most - most // 1000 - (1 << 16)


def kept_job(asking: Asking) -> str | None:
    """The last job about this folder whose files DCS kept."""
    state = asking.state or {}
    job = state.get("job")
    return job if state.get("resource") == asking.resource_id and isinstance(job, str) and job else None


@dataclass(frozen=True)
class FolderReader:
    adapter: str
    version: str = "1.0.0"
    panel: tuple[str, ...] = (FILES, MAX_UPLOAD_MB, MAX_GIB)

    def job(self, asking: Asking) -> pb.Job:
        kept = kept_job(asking)
        return pb.Job(
            collect_files=pb.CollectFiles(
                max_files=asking.panel[FILES],
                max_file_bytes=largest(asking.panel),
                max_bytes=asking.panel[MAX_GIB] * GIB,
                resend=kept is None,
                last_kept_job_id=kept or "",
            )
        )

    def files(self, finished: pb.JobFinished) -> Sequence[BridgeFile | BridgeBundle]:
        if any(part.WhichOneof("content") != "file" for part in finished.parts):
            raise ValueError("a part is no file")
        found: list[BridgeFile | BridgeBundle] = []
        for part in finished.parts:
            this, before = BridgeFile(part, part.file.name), found[-1] if found else None
            stem, end = _split(this.name)
            if end in MEMOS and isinstance(before, BridgeFile) and _split(before.name) == (stem, TABLE):
                name = before.name.rpartition(".")[0]
                found[-1] = BridgeBundle(f"{name}.zip", None, (before, this))
            else:
                found.append(this)
        return found

    def remember(self, asking: Asking, asked: pb.Job, finished: pb.JobFinished) -> Mapping[str, Any]:
        return {"resource": asking.resource_id, "job": finished.job_id}


FOLDER_READERS: Final = tuple(FolderReader(adapter) for adapter in FOLDER_ADAPTERS)
