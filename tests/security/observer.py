"""The corpus harness in a process of its own, under the sandbox job's limits, for ``test_damaged_files`` (P1-T14).

Each file goes through its own sandbox job process in production, so a parser that crashes the process (a C or Rust
library on a damaged file) or exhausts its memory harms nothing else. The fuzzer gets the same here: this worker reads
one path per line on stdin and writes one JSON result per line; when a parser takes it down, the test reports how and
starts another. Limits as ``parse_sandbox.job.apply_limits`` sets them (Linux only), at the sandbox's default memory
cap; time is limited from the test side, per file (this process lives across many). After a ``failed`` result the
test stops this process, so a file that ran out of memory leaves nothing behind for the next.

    python tests/security/observer.py <memory MiB>
"""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import io
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CPU_S = 24 * 3600  # cumulative for the whole run: the test's per-file timeout is the real limit
FILE_MB = 8192  # the sandbox's default largest output file
MEMORY_LIMIT = "memory limit reached"
# The compiled libraries the parsers import only when a file needs them (statistical, columnar, PDF).
PRELOADED = ("pyreadstat", "fastavro", "pyarrow.parquet", "pypdfium2", "pypdfium2.raw", "pdfplumber")


def main() -> None:
    # Results go to the real stdout; libraries that print to stdout write to stderr instead.
    results = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)
    harness_path = ROOT / "tests" / "corpus" / "harness.py"
    spec = importlib.util.spec_from_file_location("corpus_harness_observer", harness_path)
    assert spec is not None and spec.loader is not None
    harness = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = harness
    spec.loader.exec_module(harness)

    import pyarrow as pa

    from parse_sandbox.job import apply_limits

    # A sandbox job is a fresh process per file, which maps a parser's compiled library with all its address space
    # free. This one lives across hundreds of files, and on CI's x86 runners a library first loaded after many of
    # them no longer fitted under the limit ("failed to map segment from shared object": pdfium; pyreadstat as an
    # ImportError), which the test read as the parser crashing. Load them first, as a fresh job would find room to.
    for name in PRELOADED:
        with contextlib.suppress(ImportError):  # an optional parser this environment does not install
            importlib.import_module(name)
    pa.set_cpu_count(1)  # as a sandbox job: one core, predictable memory under the address-space limit
    pa.set_io_thread_count(1)
    apply_limits(int(sys.argv[1]), CPU_S, FILE_MB)
    for line in io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8"):
        try:
            result: list[object] = ["ok", harness.observe(Path(line.rstrip("\n")))]
        except MemoryError:
            result = ["failed", MEMORY_LIMIT]
        except BaseException as exc:  # handed to the test, which fails on it
            result = ["raised", f"{type(exc).__name__}: {exc}"]
        results.write(json.dumps(result, default=str) + "\n")
        results.flush()


if __name__ == "__main__":
    main()
