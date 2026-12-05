"""QuickBooks IIF files (P1-T6b, ADR-0026): one table per record type, splits under their transaction, nothing
dropped."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from parse_worker.contracts import CORRUPT_FILE, NO_TABLES_FOUND, STRUCTURE_TOO_COMPLEX, SniffResult
from parse_worker.formats import ParseError, ParseSource, default_registry, quickbooks
from parse_worker.formats.quickbooks import IifParser, unquoted
from parse_worker.sniff import MIME, BytesSource, extension_of, sniff
from parse_worker.testing import snapshot

CORPUS = Path(__file__).parent / "corpus" / "quickbooks"
NL = "\n"
T = "\t"


def iif(*lines: str, end: str = "\r\n") -> bytes:
    return "".join(line + end for line in lines).encode("cp1252")


def parse(
    tmp_path: Path, data: bytes, *, encoding: str | None = None, parser: IifParser | None = None
) -> list[dict[str, Any]]:
    path = tmp_path / "books.iif"
    path.write_bytes(data)
    return snapshot(
        (parser or IifParser()).parse(ParseSource(path, SniffResult("iif", MIME["iif"], "iif", encoding)))
    )


def by_name(tables: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {t["name"]: t for t in tables}


def rows(table: dict[str, Any]) -> list[dict[str, Any]]:
    return [{k: v for k, v in r.items() if v is not None} for r in table["rows"]]


def fails(tmp_path: Path, data: bytes, **kw: Any) -> ParseError:
    with pytest.raises(ParseError) as caught:
        parse(tmp_path, data, **kw)
    return caught.value


INVOICE = (
    "!TRNS\tTRNSID\tTRNSTYPE\tDATE\tACCNT\tAMOUNT",
    "!SPL\tSPLID\tTRNSTYPE\tDATE\tACCNT\tAMOUNT",
    "!ENDTRNS",
    "TRNS\t1\tINVOICE\t7/1/2024\tAccounts Receivable\t100.00",
    "SPL\t2\tINVOICE\t7/1/2024\tSales\t-100.00",
    "ENDTRNS",
    "TRNS\t3\tCHECK\t7/2/2024\tChecking\t-5.00",
    "SPL\t4\tCHECK\t7/2/2024\tBank Charges\t5.00",
    "SPL\t5\tCHECK\t7/2/2024\tBank Charges\t0.00",
    "ENDTRNS",
)


# ----------------------------------------------------------------------------------------------- shape
def test_each_record_type_is_a_table_and_splits_hang_from_their_transaction(tmp_path: Path) -> None:
    tables = by_name(parse(tmp_path, iif("!ACCNT\tNAME\tACCNTTYPE", "ACCNT\tSales\tINC", *INVOICE)))
    assert list(tables) == ["accounts", "transactions", "transaction splits"]
    assert tables["accounts"]["locator"] == {"path": "ACCNT"}
    assert rows(tables["accounts"]) == [
        {"NAME": "Sales", "ACCNTTYPE": "INC", "__dcs_source_locator": "line=2"}
    ]
    transactions = tables["transactions"]
    assert transactions["columns"] == ["TRNSID", "TRNSTYPE", "DATE", "ACCNT", "AMOUNT"]
    assert [r["__dcs_source_locator"] for r in transactions["rows"]] == ["line=6", "line=9"]
    splits = tables["transaction splits"]
    assert splits["locator"] == {"path": "SPL", "parent": "transactions"}
    assert splits["columns"][0] == "_parent_row"
    assert [(r["_parent_row"], r["SPLID"], r["AMOUNT"]) for r in splits["rows"]] == [
        ("1", "2", "-100.00"),
        ("2", "4", "5.00"),
        ("2", "5", "0.00"),
    ]
    assert transactions["warnings"] == splits["warnings"] == []


def test_an_unknown_record_type_is_named_after_itself(tmp_path: Path) -> None:
    (table,) = parse(tmp_path, iif("!BUDGETX\tACCNT\tAMOUNT", "BUDGETX\tSales\t10"))
    assert table["name"] == "budgetx"
    assert rows(table) == [{"ACCNT": "Sales", "AMOUNT": "10", "__dcs_source_locator": "line=2"}]


def test_record_type_and_header_casing_do_not_matter(tmp_path: Path) -> None:
    (table,) = parse(tmp_path, iif("!accnt\tNAME", "Accnt\tSales"))
    assert table["name"] == "accounts" and rows(table)[0]["NAME"] == "Sales"


def test_a_repeated_header_changes_the_fields_of_the_records_after_it(tmp_path: Path) -> None:
    (table,) = parse(
        tmp_path,
        iif("!CUST\tNAME\tEMAIL", "CUST\tAsha\ta@example.com", "!CUST\tNAME\tPHONE", "CUST\tRavi\t555"),
    )
    assert table["columns"] == ["NAME", "EMAIL", "PHONE"]
    assert rows(table) == [
        {"NAME": "Asha", "EMAIL": "a@example.com", "__dcs_source_locator": "line=2"},
        {"NAME": "Ravi", "PHONE": "555", "__dcs_source_locator": "line=4"},
    ]


# --------------------------------------------------------------------------------------------- values
def test_values_lose_their_quotes_and_empty_values_are_null(tmp_path: Path) -> None:
    data = iif('!CUST\t"NAME"\tADDR\tNOTE\t', 'CUST\t"Müller & Söhne"\t\t""\t', 'CUST\t"a"b"\t"\t  ')
    (table,) = parse(tmp_path, data)
    assert table["columns"] == ["NAME", "ADDR", "NOTE"]
    assert rows(table) == [
        {"NAME": "Müller & Söhne", "__dcs_source_locator": "line=2"},
        {"NAME": 'a"b', "ADDR": '"', "NOTE": "  ", "__dcs_source_locator": "line=3"},
    ]
    assert table["warnings"] == []


def test_unquoted() -> None:
    assert [unquoted(v) for v in ['"a"', '""', '"', 'a"', '"a', "a"]] == ["a", "", '"', 'a"', '"a', "a"]


def test_values_past_the_header_go_to_extra_columns(tmp_path: Path) -> None:
    (table,) = parse(tmp_path, iif("!VEND\tNAME", "VEND\tAcme\tx\t\ty", "VEND\tBeta\t\t", "VEND\tGamma"))
    assert table["columns"] == ["NAME", "_extra_1", "_extra_3"]
    assert rows(table)[0] == {
        "NAME": "Acme",
        "_extra_1": "x",
        "_extra_3": "y",
        "__dcs_source_locator": "line=2",
    }
    assert table["warnings"] == ["1 lines have more values than their header names; see the _extra columns"]


def test_an_unnamed_field_in_the_middle_of_a_header_gets_a_column_name(tmp_path: Path) -> None:
    (table,) = parse(tmp_path, iif("!CLASS\tNAME\t\tHIDDEN", "CLASS\tRetail\t7\tN"))
    assert rows(table) == [
        {"NAME": "Retail", "_column_2": "7", "HIDDEN": "N", "__dcs_source_locator": "line=2"}
    ]


def test_blank_lines_and_line_ends_of_every_kind(tmp_path: Path) -> None:
    data = b"!ACCNT\tNAME\n\nACCNT\tA\r\n\r\nACCNT\tB\rACCNT\tC"
    (table,) = parse(tmp_path, data)
    assert [(r["NAME"], r["__dcs_source_locator"]) for r in table["rows"]] == [
        ("A", "line=3"),
        ("B", "line=5"),
        ("C", "line=6"),
    ]


# ------------------------------------------------------------------------------------- nothing dropped
def test_a_record_with_no_header_is_quarantined_as_text(tmp_path: Path) -> None:
    tables = by_name(parse(tmp_path, iif("CUST\tAsha", "!ACCNT\tNAME", "ACCNT\tSales", "VEND\tAcme\tx")))
    assert list(tables) == ["accounts", "quarantined rows"]
    assert rows(tables["quarantined rows"]) == [
        {"line": "CUST\tAsha", "__dcs_source_locator": "line=1"},
        {"line": "VEND\tAcme\tx", "__dcs_source_locator": "line=4"},
    ]
    assert tables["accounts"]["warnings"] == [
        "2 lines have a record type with no header line before them; they are kept in quarantined rows"
    ]


def test_a_split_outside_a_transaction_block_is_kept_without_a_parent(tmp_path: Path) -> None:
    data = iif(
        *INVOICE[:3], "SPL\t9\tGENERAL JOURNAL\t7/9/2024\tSales\t1.00", *INVOICE[3:6], "SPL\t10\tX\t\t\t2"
    )
    tables = by_name(parse(tmp_path, data))
    splits = tables["transaction splits"]
    assert [(r["_parent_row"], r["SPLID"]) for r in splits["rows"]] == [(None, "9"), ("1", "2"), (None, "10")]
    assert tables["transactions"]["warnings"] == [  # warnings about the file go on the first table
        "2 split lines (SPL) are outside a transaction block (TRNS … ENDTRNS)"
    ]


def test_splits_alone_still_give_an_empty_transactions_table_link(tmp_path: Path) -> None:
    """Splits with no transaction at all: the transactions table has no columns and is not handed out, so the
    splits have no ``_parent_row`` column."""
    (table,) = parse(tmp_path, iif("!SPL\tSPLID\tAMOUNT", "SPL\t1\t5.00"))
    assert table["name"] == "transaction splits"
    assert rows(table) == [{"SPLID": "1", "AMOUNT": "5.00", "__dcs_source_locator": "line=2"}]


def test_a_new_transaction_without_endtrns_starts_a_new_block(tmp_path: Path) -> None:
    data = iif(*INVOICE[:3], "TRNS\t1\tA", "SPL\t2\tA", "TRNS\t3\tB", "SPL\t4\tB")
    splits = by_name(parse(tmp_path, data))["transaction splits"]
    assert [r["_parent_row"] for r in splits["rows"]] == ["1", "2"]


# ---------------------------------------------------------------------------------------- encodings
def test_the_windows_code_page_is_detected(tmp_path: Path) -> None:
    data = iif("!CUST\tNAME\tBADDR1", "CUST\tMüller & Söhne GmbH\tHauptstraße 5 – Köln (€)")
    (table,) = parse(tmp_path, data)
    assert rows(table)[0]["BADDR1"] == "Hauptstraße 5 – Köln (€)"


@pytest.mark.parametrize("encoding", [None, "utf-8", "utf-8-sig"])
def test_a_byte_order_mark_is_not_part_of_the_first_record_type(tmp_path: Path, encoding: str | None) -> None:
    data = "﻿!ACCNT\tNAME\r\nACCNT\tCafé\r\n".encode()
    (table,) = parse(tmp_path, data, encoding=encoding)
    assert table["name"] == "accounts" and rows(table)[0]["NAME"] == "Café"


def test_the_sniffed_code_page_wins(tmp_path: Path) -> None:
    data = "!ACCNT\tNAME\nACCNT\tŁódź\n".encode("cp1250")
    (table,) = parse(tmp_path, data, encoding="cp1250")
    assert rows(table)[0]["NAME"] == "Łódź"


def test_undecodable_bytes_are_replaced_and_counted(tmp_path: Path) -> None:
    (table,) = parse(tmp_path, b"!ACCNT\tNAME\nACCNT\tA\xff\xfeB\n", encoding="utf-8")
    assert rows(table)[0]["NAME"] == "A��B"
    assert table["warnings"] == [
        "2 bytes could not be read as text in the file's code page and were replaced"
    ]


# ------------------------------------------------------------------------------------------- refusals
def test_a_file_with_only_headers_holds_no_tables(tmp_path: Path) -> None:
    error = fails(tmp_path, iif(*INVOICE[:3], "ENDTRNS", ""))
    assert error.reason == NO_TABLES_FOUND


def test_a_line_longer_than_the_limit_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(quickbooks, "MAX_LINE", 20)
    (table,) = parse(tmp_path, iif("!ACCNT\tNAME", "ACCNT\t" + "x" * 14))  # exactly 20, then CRLF
    assert rows(table)[0]["NAME"] == "x" * 14
    error = fails(tmp_path, iif("!ACCNT\tNAME", "ACCNT\t" + "x" * 15))
    assert error.reason == CORRUPT_FILE and "longer than 20 characters" in str(error)


def test_too_many_record_types_are_refused(tmp_path: Path) -> None:
    data = iif(*(f"!T{i}\tA" for i in range(3)), *(f"T{i}\tv" for i in range(3)))
    error = fails(tmp_path, data, parser=IifParser(max_tables=2))
    assert error.reason == STRUCTURE_TOO_COMPLEX


# --------------------------------------------------------------------------------------- routing, corpus
def test_iif_files_go_to_the_quickbooks_parser() -> None:
    chosen = default_registry().choose(SniffResult("iif", MIME["iif"]))
    assert chosen is not None and chosen.name == "quickbooks"


def test_corpus_snapshot(tmp_path: Path) -> None:
    """Sniff, route and parse the corpus file; compare with ``books.iif.json``. ``DCS_UPDATE_GOLDEN=1`` rewrites
    the snapshot (review the diff)."""
    path = CORPUS / "books.iif"
    data = path.read_bytes()
    sniffed = sniff(BytesSource(data), extension_of(path.name))
    assert sniffed.format == "iif"
    parser = default_registry().choose(sniffed)
    assert parser is not None and parser.name == "quickbooks"
    local = tmp_path / "input"
    local.write_bytes(data)
    got = snapshot(parser.parse(ParseSource(local, sniffed)))
    golden = path.with_name(path.name + ".json")
    if os.environ.get("DCS_UPDATE_GOLDEN"):
        golden.write_text(json.dumps(got, ensure_ascii=False, indent=2) + NL, encoding="utf-8", newline=NL)
    assert got == json.loads(golden.read_text(encoding="utf-8"))
