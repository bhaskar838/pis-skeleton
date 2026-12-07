"""One sandbox job in its own process: ``python -m parse_sandbox.job <job dir>`` (P1-T3b, ADR-0013).

The server writes ``<job dir>/input`` (the file; a dBase table's memo file beside it as ``memo.fpt``/``memo.dbt``, a
fixed-width file's copybook as ``memo.cpy``) and ``job.json`` (the operation: ``parse`` with a parser, or
``expand`` an archive one level (ADR-0024); the sniff result and the limits), starts this process and waits for it.
Before touching the file the process caps its address space, CPU time, file size, open files and core dumps (Linux),
so a parser that runs away on a hostile file dies alone and the next job starts clean. The outcome goes to
``result.json``: the datasets written under ``out/``, the members under ``members/``, or a quarantine reason.
Exception messages are never reported (they can quote values from the file); only the exception type is.
"""

from __future__ import annotations

import importlib
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from parse_worker.contracts import ARCHIVE_LIMIT_EXCEEDED, SniffResult
from parse_worker.formats import ParseError, ParseSource, Registry, default_registry, parse_to_bronze
from parse_worker.formats.archive import LISTING, Limits, OutputError, expand
from parse_worker.formats.base import rust_panic
from parse_worker.sandbox_protocol import MAX_FRAME, MEMO_KINDS, PARSE_FAILED, failure

MIB = 1024 * 1024
MEMO_FILES = frozenset(f"memo.{kind}" for kind in MEMO_KINDS)
LISTING_LIMIT = MAX_FRAME // 2  # an expansion's description travels in one frame; JSON escaping may grow it


def apply_limits(memory_mb: int, cpu_s: int, file_mb: int, open_files: int = 256) -> bool:
    """Returns whether the limits are in force (always on Linux, where the sandbox runs)."""
    if sys.platform == "linux":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (memory_mb * MIB, memory_mb * MIB))
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_s, cpu_s + 5))
        resource.setrlimit(resource.RLIMIT_FSIZE, (file_mb * MIB, file_mb * MIB))
        resource.setrlimit(resource.RLIMIT_NOFILE, (open_files, open_files))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        return True
    else:
        return False  # developer machines running the unit tests; the sandbox container is Linux


def load_registry(spec: str | None) -> Registry:
    if not spec:
        return default_registry()
    module, _, attr = spec.partition(":")
    registry = getattr(importlib.import_module(module), attr)()
    if not isinstance(registry, Registry):
        raise TypeError(f"{spec} did not return a Registry")
    return registry


def run(job_dir: Path) -> dict[str, Any]:
    job = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    apply_limits(job["memory_mb"], job["cpu_s"], job["file_mb"], job.get("open_files", 256))
    try:
        import pyarrow as pa

        pa.set_cpu_count(1)  # one job, one core: predictable memory under the address-space limit
        pa.set_io_thread_count(1)
        sniff = SniffResult(**job["sniff"])
        if job.get("op") == "expand":
            members = job_dir / "members"
            members.mkdir()
            expansion = expand(job_dir / "input", sniff.format, members, Limits(**job["limits"]))
            listing = {"ok": True, "expansion": expansion.as_dict()}
            if len(json.dumps(listing, ensure_ascii=False, separators=(",", ":")).encode()) > LISTING_LIMIT:
                return failure(ARCHIVE_LIMIT_EXCEEDED, LISTING)
            return listing
        parser = load_registry(job.get("registry")).get(job["parser"])
        out = job_dir / "out"
        out.mkdir()
        memo = job.get("memo")  # written by the server: memo.fpt, memo.dbt or memo.cpy, never a client's name
        memo_path = job_dir / memo if memo in MEMO_FILES else None
        ocr = tuple(job.get("ocr") or ())  # checked by the server: Tesseract language codes (ADR-0040)
        source = ParseSource(job_dir / "input", sniff, memo_path, ocr_languages=ocr)
        datasets = parse_to_bronze(parser, source, out)
    except ParseError as exc:
        return failure(exc.reason, exc.detail[:500])
    except MemoryError:
        return failure(PARSE_FAILED, "memory limit reached")
    except OutputError as exc:
        return failure(PARSE_FAILED, f"output could not be written ({exc})")
    except Exception as exc:  # noqa: BLE001 - any parser bug quarantines the file instead of crashing the sandbox
        return failure(PARSE_FAILED, type(exc).__name__)
    except BaseException as exc:  # a panic in a Rust extension is a bug too; Ctrl-C and exit are not
        if not rust_panic(exc):
            raise
        return failure(PARSE_FAILED, type(exc).__name__)
    return {"ok": True, "datasets": [asdict(ds) for ds in datasets]}


def main() -> None:
    job_dir = Path(sys.argv[1])
    result = run(job_dir)
    (job_dir / "result.json").write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
