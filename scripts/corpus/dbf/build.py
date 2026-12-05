"""Regenerates the dBase / FoxPro fixtures (P1-T6a) in services/parse_worker/tests/corpus/dbf.

Usage: ``uv run python scripts/corpus/dbf/build.py``. Every value is made up; the files are written with
``parse_worker.testing.make_dbf`` (byte layouts per the dBase III, FoxPro 2 and Visual FoxPro table structures), so
they are deterministic. Then refresh the snapshots: ``DCS_UPDATE_GOLDEN=1 uv run pytest
services/parse_worker/tests/test_dbf.py -k corpus`` and review the diff.
"""

from __future__ import annotations

import struct
import sys
from pathlib import Path

from parse_worker.testing import DbfField, make_dbf, make_fpt

F = DbfField
OUT = Path(__file__).resolve().parents[3] / "services" / "parse_worker" / "tests" / "corpus" / "dbf"


def ledger() -> bytes:
    """A dBase III ledger, as a Clipper or dBase program would leave it: no code page declared, a deleted entry."""
    fields = [F("VCH_NO", "C", 8), F("VCH_DATE", "D", 8), F("PARTY", "C", 30), F("DR", "N", 12, 2), F("CR", "N", 12, 2)]
    rows = [
        [b"JV/001", b"20230401", b"Opening Balance", b"   150000.00", b""],
        [b"SL/014", b"20230405", b"Sharma & Sons, Indore", b"    23600.00", b""],
        [b"RC/009", b"20230410", b"Sharma & Sons, Indore", b"", b"    23600.00"],
        [b"SL/015", b"20230412", b"Cancelled voucher", b"     1000.00", b""],
        [b"PY/003", b"20230430", b"Rent - April", b"", b"    18000.00"],
    ]
    return make_dbf(fields, rows, version=0x03, language_driver=0x00, deleted=[3])


def parties() -> tuple[bytes, bytes]:
    """A FoxPro 2.x party master with a memo file (.fpt), Windows code page declared."""
    memo, (first, second) = make_fpt(
        [(1, b"Credit limit raised in March.\r\nCall before dispatch."), (1, "Prefers cheque; café owner".encode("cp1252"))]
    )
    fields = [
        F("CODE", "C", 6),
        F("NAME", "C", 30),
        F("GSTIN", "C", 15),
        F("ACTIVE", "L", 1),
        F("LIMIT", "N", 10, 0),
        F("REMARKS", "M", 10),
    ]
    rows = [
        [b"P0001", b"Arjun Traders", b"27AAAPA1234A1Z5", b"T", b"    500000", str(first).rjust(10).encode()],
        [b"P0002", "Café Udupi".encode("cp1252"), b"", b"F", b"     25000", str(second).rjust(10).encode()],
        [b"P0003", b"Walk-in customer", b"", b"T", b"", b""],
    ]
    return make_dbf(fields, rows, version=0xF5, language_driver=0x03), memo


def stock() -> bytes:
    """A Visual FoxPro stock table: integer, currency, datetime, double, nullable fields and _NullFlags."""
    fields = [
        F("ITEM_ID", "I", 4),
        F("ITEM", "C", 20),
        F("RATE", "Y", 8),
        F("UPDATED", "T", 8, flags=0x02),
        F("WEIGHT", "B", 8, 3, flags=0x02),
        F("_NullFlags", "0", 1, flags=0x05),
    ]
    rows = [
        [struct.pack("<i", 101), b"Basmati rice 25kg", struct.pack("<q", 18_500_000), struct.pack("<II", 2460036, 36_000_000), struct.pack("<d", 25.0), b"\x00"],
        [struct.pack("<i", 102), b"Toor dal 1kg", struct.pack("<q", 1_450_000), bytes(8), struct.pack("<d", 1.0), b"\x01"],
        [struct.pack("<i", 103), b"Loose sugar", struct.pack("<q", 420_000), struct.pack("<II", 2460040, 0), bytes(8), b"\x02"],
    ]
    return make_dbf(fields, rows, version=0x30, language_driver=0x03)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "ledger.dbf").write_bytes(ledger())
    table, memo = parties()
    (OUT / "parties.dbf").write_bytes(table)
    (OUT / "parties.fpt").write_bytes(memo)
    (OUT / "stock.dbf").write_bytes(stock())
    sys.stdout.write(f"written to {OUT}\n")


if __name__ == "__main__":
    main()
