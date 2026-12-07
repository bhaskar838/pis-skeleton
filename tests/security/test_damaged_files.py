"""Damaged and hostile files end as tables or as a quarantine with a reason, never as a parser crash (P1-T14).

The parse sandbox turns any exception into ``PARSE_FAILED`` (``parse_sandbox.job``), so a parser bug never takes the
worker down; but a damaged file should be recognised as such (``CORRUPT_FILE``, ``NO_TABLES_FOUND``, a limit's own
reason), not fail on an ``IndexError``. Hypothesis damages Messy Data Corpus files of every parser family (bit flips,
truncation, inserted, zeroed and repeated bytes) and writes random bytes behind each family's magic number; each
result goes through the corpus harness (sniff, route, parse or expand, as the worker would), and no ``PARSE_FAILED``
may appear anywhere in it.

The files go through ``observer.py``, a worker process under the sandbox job's limits (memory, file size), as each
file goes through its own sandbox job process: a C or Rust library that crashes the process (ReadStat did, on a
damaged SPSS dictionary) or runs out of memory shows as ``PARSE_FAILED`` with the signal, the way the sandbox
reports it, and Hypothesis shrinks it like any other failure instead of the run dying; a file that takes longer than
``TIMEOUT_S`` fails too. The worker is restarted after a crash, and a crash, timeout or memory failure is checked
again on a fresh worker so it cannot come from an earlier file's leftovers.
"""

from __future__ import annotations

import atexit
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import IO, Any

import pyarrow as pa
import pyarrow.feather as feather
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from parse_worker.sandbox_protocol import PARSE_FAILED
from parse_worker.testing import Sheet, make_ods, make_xls

ROOT = Path(__file__).resolve().parents[2]
CORPUS = ROOT / "fixtures" / "corpus"

# One or two files per parser family (and the containers), from the corpus.
SEEDS = [
    "e_chaos_co/ragged_quotes.csv",
    "a_northwind_fitness/meta_leads.csv",
    "e_chaos_co/two_tables_one_sheet.xlsx",
    "a_northwind_fitness/members.xlsx",
    "b_kesari_naturals/products.json",
    "b_kesari_naturals/customers.jsonl",
    "c_arjun_traders/tally_masters.xml",
    "c_arjun_traders/tally_daybook_fy2024-25.xml",
    "d_brightpath_agency/quickbooks_export.iif",
    "c_arjun_traders/stock.dbf",
    "a_northwind_fitness/front_desk_app.sqlite",
    "b_kesari_naturals/ga4_events.parquet",
    "b_kesari_naturals/abandoned_carts.feather",
    "d_brightpath_agency/client_survey_2025.sav",
    "d_brightpath_agency/market_research_panel.dta",
    "c_arjun_traders/hdfc_mt940_2024-q3.sta",
    "d_brightpath_agency/barclays_2025-11.ofx",
    "d_brightpath_agency/wise_eur_2025-11.xml",
    "d_brightpath_agency/ms_money_2009.qif",
    "a_northwind_fitness/trainer_contacts.vcf",
    "a_northwind_fitness/class_calendar.ics",
    "b_kesari_naturals/supplier_invoice.eml",
    "d_brightpath_agency/finance_inbox.mbox",
    "c_arjun_traders/foxpro_backup.zip",
    "e_chaos_co/mainframe_extract.zip",
    "e_chaos_co/macro_workbook.xlsm",
    "a_northwind_fitness/branch_targets.tsv",
    "e_chaos_co/utf16be_no_bom.txt",
    "a_northwind_fitness/whatsapp_group_export.txt",
    "c_arjun_traders/billing_2016.mdb",
    "c_arjun_traders/bank_statement_2024-04.pdf",  # read as the parse-docs sandbox would, without Docling
]

# Formats the corpus has no file of, built here.


def compressed_carts(codec: str) -> bytes:
    """The corpus's Feather file written compressed, as pandas writes Feather: damage reaches the decompressor."""
    carts = feather.read_table(CORPUS / "b_kesari_naturals/abandoned_carts.feather")
    sink = pa.BufferOutputStream()
    feather.write_feather(carts, sink, compression=codec)
    return bytes(sink.getvalue().to_pybytes())


GENERATED: dict[str, Callable[[], bytes]] = {
    "generated/members.xls": lambda: make_xls(
        [
            Sheet(
                "Members",
                [["Members"], ["id", "name", "joined"], [1, "Asha", 45383.0], [2, "Ravi", "2024-04-02"]],
                merges=[(0, 0, 0, 2)],
            )
        ]
    ),
    "generated/members.ods": lambda: make_ods(
        [
            Sheet("Members", [["id", "name", "fee"], [1, "Asha", 1200.5], [2, "Ravi", None]]),
            Sheet("Notes", [["x"]]),
        ]
    ),
    "generated/carts_lz4.arrow": lambda: compressed_carts("lz4"),
    "generated/carts_zstd.arrow": lambda: compressed_carts("zstd"),
}

# What each family's files start with; random bytes follow.
MAGICS = [
    (b"PK\x03\x04", "x.xlsx"),
    (b"PK\x03\x04", "x.zip"),
    (b"SQLite format 3\x00", "x.sqlite"),
    (b"PAR1", "x.parquet"),
    (b"ARROW1\x00\x00", "x.arrow"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "x.xls"),
    (b"\x03\x7c\x0c\x05", "x.dbf"),
    (b"\x30\x7c\x0c\x05", "x.dbf"),
    (b"$FL2", "x.sav"),
    (b"<stata_dta><header><release>118</release>", "x.dta"),
    (b"OFXHEADER:100\r\nDATA:OFXSGML\r\n\r\n<OFX>", "x.ofx"),
    (b"{1:F01", "x.sta"),
    (b"!Type:Bank\r\n", "x.qif"),
    (b"BEGIN:VCARD\r\n", "x.vcf"),
    (b"BEGIN:VCALENDAR\r\n", "x.ics"),
    (b"<ENVELOPE>", "x.xml"),
    (b'{"a": [', "x.json"),
    (b"From a@b Mon Jan  1 00:00:00 2024\n", "x.mbox"),
    (b"\x1f\x8b\x08", "x.gz"),
    (b"ustar", "x.tar"),
]


def failures(result: Any, where: str = "file") -> list[str]:
    """Every PARSE_FAILED in a harness result: the file's, an e-mail's own table's or a member's."""
    found = []
    if isinstance(result, dict):
        if result.get("reason") == PARSE_FAILED:
            found.append(f"{where}: {result.get('detail')}")
        for key, value in result.items():
            name = value.get("path", where) if isinstance(value, dict) else where
            found += failures(value, f"{where}/{key}" if key in ("root",) else name)
    elif isinstance(result, list):
        for item in result:
            found += failures(item, item.get("path", where) if isinstance(item, dict) else where)
    return found


OBSERVER = Path(__file__).with_name("observer.py")
MEMORY_MB = 1536  # the parse sandbox's default job_memory_mb
TIMEOUT_S = 120  # per file; the fuzzed files take well under a second each


def parse_failed(detail: str) -> dict[str, str]:
    return {"outcome": "quarantined", "reason": PARSE_FAILED, "detail": detail}


class Observer:
    """``observer.py`` as a long-lived process: started on first use and again after a parser takes it down."""

    def __init__(self) -> None:
        self.process: subprocess.Popen[str] | None = None
        self.results: queue.Queue[str] = queue.Queue()
        self.files = 0  # sent to the current process

    def observe(self, path: Path) -> Any:
        result = self._once(path)
        if self.files > 1 and _process_trouble(result):  # again on a fresh process: not a leftover's doing
            self.stop()
            result = self._once(path)
        return result

    def _once(self, path: Path) -> Any:
        if self.process is None or self.process.poll() is not None:
            self._start()
        assert self.process is not None and self.process.stdin is not None
        self.files += 1
        try:
            self.process.stdin.write(f"{path}\n")
            self.process.stdin.flush()
            line = self.results.get(timeout=TIMEOUT_S)
        except queue.Empty:
            self.stop()
            return parse_failed(f"the parser took longer than {TIMEOUT_S} s")
        except BrokenPipeError:
            line = ""
        if not line:  # the process ended
            code = self._reap()
            how = f"signal {-code}" if code < 0 else f"code {code}"
            return parse_failed(f"the parser process ended with {how}")
        kind, value = json.loads(line)
        if kind == "raised":
            raise AssertionError(f"the harness raised {value}")
        if kind == "failed":  # out of memory: the next file gets a fresh process
            self.stop()
            return parse_failed(value)
        return value

    def _start(self) -> None:
        self.process = subprocess.Popen(  # noqa: S603 - fixed arguments, our own script
            [sys.executable, str(OBSERVER), str(MEMORY_MB)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            cwd=ROOT,
        )
        self.results, self.files = queue.Queue(), 0
        threading.Thread(target=_pump, args=(self.process.stdout, self.results), daemon=True).start()

    def stop(self) -> None:
        if self.process is not None:
            self.process.kill()
            self._reap()

    def _reap(self) -> int:
        """Wait for the ended process and close its input; the pump closes its output."""
        assert self.process is not None
        code = self.process.wait()
        if self.process.stdin is not None:
            with suppress(OSError):
                self.process.stdin.close()
        self.process = None
        return code


def _process_trouble(result: Any) -> bool:
    """A crash, a timeout or exhausted memory, which an earlier file can cause (a corrupted heap, fragmented memory);
    an exception's name alone is the parser's own doing."""
    details = [failure.rsplit(": ", 1)[-1] for failure in failures(result)]
    return any("Memory" in detail or not detail.isidentifier() for detail in details)


def _pump(stream: IO[str], results: queue.Queue[str]) -> None:
    """The worker's result lines, then "" when its output ends; a thread, so the test can stop waiting."""
    with stream:
        for line in stream:
            results.put(line)
    results.put("")


OBSERVER_PROCESS = Observer()
atexit.register(OBSERVER_PROCESS.stop)


def observe(data: bytes, name: str) -> Any:
    with tempfile.TemporaryDirectory(prefix="dcs-security-") as tmp:
        path = Path(tmp) / name
        path.write_bytes(data)
        return OBSERVER_PROCESS.observe(path)


@st.composite
def damaged(draw: st.DrawFn, data: bytes) -> bytes:
    out = bytearray(data)
    for _ in range(draw(st.integers(1, 4))):
        if not out:
            break
        op = draw(st.sampled_from(["flip", "truncate", "insert", "zero", "repeat"]))
        at = draw(st.integers(0, len(out) - 1))
        if op == "flip":
            out[at] ^= 1 << draw(st.integers(0, 7))
        elif op == "truncate":
            del out[at:]
        elif op == "insert":
            out[at:at] = draw(st.binary(min_size=1, max_size=16))
        elif op == "zero":
            end = min(len(out), at + draw(st.integers(1, 64)))
            out[at:end] = bytes(end - at)
        else:
            chunk = out[at : at + draw(st.integers(1, 64))]
            out[at:at] = chunk * draw(st.integers(1, 4))
    return bytes(out)


FUZZ = settings(
    max_examples=int(os.environ.get("DCS_FUZZ_EXAMPLES", "25")),
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)


def skip_without_tools(seed: str) -> None:
    if seed.endswith(".mdb"):
        from parse_worker.formats.access import tools_available

        if not tools_available():
            pytest.skip("mdbtools is not installed here")


def seed_bytes(seed: str) -> bytes:
    return GENERATED[seed]() if seed in GENERATED else (CORPUS / seed).read_bytes()


@pytest.mark.parametrize("seed", [*SEEDS, *GENERATED])
@FUZZ
@given(data=st.data())
def test_a_damaged_file_is_quarantined_with_a_reason_never_a_crash(seed: str, data: st.DataObject) -> None:
    """A PDF's reader may raise as well: ``observe`` lets that through, and the test fails on it."""
    skip_without_tools(seed)
    original = seed_bytes(seed)
    broken = data.draw(damaged(original), label="damaged")
    result = observe(broken, Path(seed).name)
    assert not failures(result), failures(result)


@pytest.mark.parametrize(("magic", "name"), MAGICS, ids=[name for _, name in MAGICS])
@FUZZ
@given(tail=st.binary(max_size=4096))
def test_random_bytes_behind_a_magic_number_are_quarantined_with_a_reason(
    magic: bytes, name: str, tail: bytes
) -> None:
    result = observe(magic + tail, name)
    assert not failures(result), failures(result)
