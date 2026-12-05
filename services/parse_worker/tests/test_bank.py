"""Bank statements (P1-T6c, ADR-0027): OFX/QFX/QBO, QIF, MT940 and CAMT.053 → statements and transactions."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from parse_worker.contracts import (
    CORRUPT_FILE,
    NO_TABLES_FOUND,
    STRUCTURE_TOO_COMPLEX,
    UNKNOWN_ENCODING,
    UNSAFE_XML,
    SniffResult,
)
from parse_worker.formats import ParseError, ParseSource, camt, default_registry, ofx, textio
from parse_worker.formats.bank import BankParser
from parse_worker.formats.ofx import unescape
from parse_worker.formats.structured import StructuredParser
from parse_worker.sniff import MIME, BytesSource, extension_of, sniff
from parse_worker.testing import snapshot

CORPUS = Path(__file__).parent / "corpus" / "bank"
NL = "\n"
EXTENSIONS = {"ofx": ".ofx", "qif": ".qif", "mt940": ".sta", "camt053": ".xml"}
LOC = "__dcs_source_locator"


def parse(
    tmp_path: Path, data: bytes, fmt: str, *, encoding: str | None = None, parser: BankParser | None = None
) -> list[dict[str, Any]]:
    path = tmp_path / f"statement{EXTENSIONS[fmt]}"
    path.write_bytes(data)
    sniffed = SniffResult(fmt, MIME[fmt], EXTENSIONS[fmt], encoding)
    return snapshot((parser or BankParser()).parse(ParseSource(path, sniffed)))


def by_name(tables: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {t["name"]: t for t in tables}


def rows(table: dict[str, Any]) -> list[dict[str, Any]]:
    return [{k: v for k, v in r.items() if v is not None} for r in table["rows"]]


def fails(tmp_path: Path, data: bytes, fmt: str, **kw: Any) -> ParseError:
    with pytest.raises(ParseError) as caught:
        parse(tmp_path, data, fmt, **kw)
    return caught.value


# ================================================================================================== OFX
def ofx1(body: str, *, charset: str = "1252", encoding: str = "USASCII", codec: str = "cp1252") -> bytes:
    header = (
        f"OFXHEADER:100\r\nDATA:OFXSGML\r\nVERSION:102\r\nSECURITY:NONE\r\nENCODING:{encoding}\r\n"
        f"CHARSET:{charset}\r\nCOMPRESSION:NONE\r\nOLDFILEUID:NONE\r\nNEWFILEUID:NONE\r\n\r\n"
    )
    return (header + body).encode(codec)


def statement(transactions: str, *, wrapper: str = "STMTTRNRS", response: str = "STMTRS") -> str:
    return (
        f"<OFX>\r\n<BANKMSGSRSV1>\r\n<{wrapper}>\r\n<TRNUID>7\r\n<STATUS>\r\n<CODE>0\r\n<SEVERITY>INFO\r\n</STATUS>\r\n"
        f"<{response}>\r\n<CURDEF>USD\r\n<BANKACCTFROM>\r\n<BANKID>121000248\r\n<ACCTID>9001\r\n"
        "<ACCTTYPE>CHECKING\r\n</BANKACCTFROM>\r\n<BANKTRANLIST>\r\n<DTSTART>20240301\r\n<DTEND>20240331\r\n"
        f"{transactions}</BANKTRANLIST>\r\n<LEDGERBAL>\r\n<BALAMT>10.00\r\n<DTASOF>20240331\r\n</LEDGERBAL>\r\n"
        f"</{response}>\r\n</{wrapper}>\r\n</BANKMSGSRSV1>\r\n</OFX>\r\n"
    )


TWO = (
    "<STMTTRN>\r\n<TRNTYPE>DEBIT\r\n<DTPOSTED>20240305\r\n<TRNAMT>-12.50\r\n<FITID>A1\r\n<NAME>Café\r\n</STMTTRN>\r\n"
    "<STMTTRN>\r\n<TRNTYPE>CREDIT\r\n<DTPOSTED>20240310\r\n<TRNAMT>22.50\r\n<FITID>A2\r\n<MEMO>Refund\r\n</STMTTRN>\r\n"
)


def test_ofx_statements_and_their_transactions(tmp_path: Path) -> None:
    tables = by_name(parse(tmp_path, ofx1(statement(TWO)), "ofx"))
    assert list(tables) == ["statements", "transactions"]
    (stmt,) = rows(tables["statements"])
    assert stmt == {
        "TRNUID": "7",
        "STATUS/CODE": "0",
        "STATUS/SEVERITY": "INFO",
        "CURDEF": "USD",
        "BANKACCTFROM/BANKID": "121000248",
        "BANKACCTFROM/ACCTID": "9001",
        "BANKACCTFROM/ACCTTYPE": "CHECKING",
        "BANKTRANLIST/DTSTART": "20240301",
        "BANKTRANLIST/DTEND": "20240331",
        "LEDGERBAL/BALAMT": "10.00",
        "LEDGERBAL/DTASOF": "20240331",
        LOC: "line=13",
    }
    transactions = tables["transactions"]
    assert transactions["locator"] == {"path": "BANKTRANLIST/STMTTRN", "parent": "statements"}
    assert rows(transactions) == [
        {"_parent_row": "1", "TRNTYPE": "DEBIT", "DTPOSTED": "20240305", "TRNAMT": "-12.50", "FITID": "A1",
         "NAME": "Café", LOC: "line=29"},
        {"_parent_row": "1", "TRNTYPE": "CREDIT", "DTPOSTED": "20240310", "TRNAMT": "22.50", "FITID": "A2",
         "MEMO": "Refund", LOC: "line=36"},
    ]  # fmt: skip


def test_a_statement_without_its_reply_wrapper_is_still_a_statement(tmp_path: Path) -> None:
    body = "<OFX><BANKMSGSRSV1><STMTRS><CURDEF>EUR<BANKTRANLIST><STMTTRN><TRNAMT>1</STMTTRN></BANKTRANLIST></STMTRS>"
    tables = by_name(parse(tmp_path, ofx1(body + "</BANKMSGSRSV1></OFX>"), "ofx"))
    assert rows(tables["statements"]) == [{"CURDEF": "EUR", LOC: "line=11"}]
    assert rows(tables["transactions"])[0]["_parent_row"] == "1"


def test_an_open_tag_followed_by_a_tag_is_an_empty_element(tmp_path: Path) -> None:
    """``<MEMO>`` with nothing after it is not an aggregate: what follows belongs to the transaction."""
    txn = (
        "<STMTTRN>\r\n<TRNTYPE>DEBIT\r\n<MEMO>\r\n<NAME>Shop\r\n<PAYEE>\r\n<CITY>Pune\r\n</PAYEE>\r\n"
        "<TRNAMT>-1\r\n</STMTTRN>\r\n"
    )
    (txn_row,) = rows(by_name(parse(tmp_path, ofx1(statement(txn)), "ofx"))["transactions"])
    assert {k: v for k, v in txn_row.items() if k != LOC} == {
        "_parent_row": "1",
        "TRNTYPE": "DEBIT",
        "NAME": "Shop",
        "PAYEE/CITY": "Pune",
        "TRNAMT": "-1",
    }


def test_closed_value_tags_and_ofx_2_xml_read_like_sgml(tmp_path: Path) -> None:
    closed = (
        "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20240305</DTPOSTED><TRNAMT>-12.50</TRNAMT><FITID>A1</FITID>"
        "<NAME>Café</NAME></STMTTRN><STMTTRN><TRNTYPE>CREDIT</TRNTYPE><DTPOSTED>20240310</DTPOSTED>"
        "<TRNAMT>22.50</TRNAMT><FITID>A2</FITID><MEMO>Refund</MEMO><NAME></NAME></STMTTRN>"
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<?OFX OFXHEADER="200" VERSION="211" SECURITY="NONE"?>\n'
        + statement(closed).replace("<TRNUID>7", "<TRNUID>7</TRNUID>")
    )
    sgml = by_name(parse(tmp_path, ofx1(statement(TWO)), "ofx"))
    for data in (ofx1(statement(closed)), xml.encode()):
        got = by_name(parse(tmp_path, data, "ofx"))
        for name in ("statements", "transactions"):
            assert [{k: v for k, v in r.items() if k != LOC} for r in got[name]["rows"]] == [
                {k: v for k, v in r.items() if k != LOC} for r in sgml[name]["rows"]
            ]


def test_entities_are_decoded_and_unknown_ones_kept() -> None:
    assert unescape("A &amp; B &lt;x&gt; &quot;q&quot; &apos;") == 'A & B <x> "q" \''
    assert unescape("caf&#233; caf&#xE9;&nbsp;!") == "café café\xa0!"
    assert unescape("&bogus; &#0; &#xD800; & alone") == "&bogus; &#0; &#xD800; & alone"


def test_a_tag_repeated_in_one_row_keeps_every_value(tmp_path: Path) -> None:
    txn = "<STMTTRN><TRNAMT>-1<MEMO>first<MEMO>second</STMTTRN>"
    (txn_row,) = rows(by_name(parse(tmp_path, ofx1(statement(txn)), "ofx"))["transactions"])
    assert txn_row["MEMO"] == "first\nsecond"


def test_credit_card_and_investment_statements(tmp_path: Path) -> None:
    body = (
        "<OFX><CREDITCARDMSGSRSV1><CCSTMTTRNRS><TRNUID>1<CCSTMTRS><CURDEF>USD<CCACCTFROM><ACCTID>4111</CCACCTFROM>"
        "<BANKTRANLIST><STMTTRN><TRNAMT>-5</STMTTRN></BANKTRANLIST></CCSTMTRS></CCSTMTTRNRS></CREDITCARDMSGSRSV1>"
        "<INVSTMTMSGSRSV1><INVSTMTTRNRS><TRNUID>2<INVSTMTRS><INVACCTFROM><ACCTID>I-1</INVACCTFROM>"
        "<INVTRANLIST><DTSTART>20240301<BUYSTOCK><INVBUY><UNITS>10</INVBUY><BUYTYPE>BUY</BUYSTOCK>"
        "<INCOME><INVTRAN><FITID>D1</INVTRAN><TOTAL>1.25</INCOME></INVTRANLIST>"
        "<INVPOSLIST><POSMF><INVPOS><UNITS>3</INVPOS></POSMF></INVPOSLIST></INVSTMTRS></INVSTMTTRNRS>"
        "</INVSTMTMSGSRSV1><SECLISTMSGSRSV1><SECLIST><MFINFO><SECINFO><SECNAME>Index Fund</SECINFO></MFINFO>"
        "</SECLIST></SECLISTMSGSRSV1></OFX>"
    )
    tables = by_name(parse(tmp_path, ofx1(body), "ofx"))
    assert list(tables) == [
        "statements",
        "transactions",
        "investment transactions",
        "positions",
        "securities",
    ]
    assert [
        r.get("CCACCTFROM/ACCTID") or r.get("INVACCTFROM/ACCTID") for r in tables["statements"]["rows"]
    ] == [
        "4111",
        "I-1",
    ]
    assert [(r["_parent_row"], r["_type"]) for r in tables["investment transactions"]["rows"]] == [
        ("2", "BUYSTOCK"),
        ("2", "INCOME"),
    ]
    assert rows(tables["investment transactions"])[0]["INVBUY/UNITS"] == "10"
    assert tables["statements"]["rows"][1]["INVTRANLIST/DTSTART"] == "20240301"
    assert rows(tables["positions"])[0]["_type"] == "POSMF"
    assert tables["securities"]["locator"] == {"path": "SECLIST"}  # not under a statement
    assert rows(tables["securities"]) == [
        {"_type": "MFINFO", "SECINFO/SECNAME": "Index Fund", LOC: "line=11"}
    ]


def test_the_sign_on_is_its_own_table(tmp_path: Path) -> None:
    body = "<OFX><SIGNONMSGSRSV1><SONRS><DTSERVER>20240402<FI><ORG>B &amp; L<FID>9</FI><INTU.BID>9</SONRS>"
    tables = by_name(parse(tmp_path, ofx1(body + "</SIGNONMSGSRSV1>" + statement(TWO)[5:]), "ofx"))
    assert list(tables) == ["statements", "transactions", "sign-on"]
    assert rows(tables["sign-on"]) == [
        {"DTSERVER": "20240402", "FI/ORG": "B & L", "FI/FID": "9", "INTU.BID": "9", LOC: "line=11"}
    ]


def test_values_outside_the_tables_and_stray_end_tags_are_counted(tmp_path: Path) -> None:
    body = statement(TWO).replace(
        "</OFX>",
        "<SIGNUPMSGSRSV1><ACCTINFOTRNRS><TRNUID>9<DESC>x</ACCTINFOTRNRS></SIGNUPMSGSRSV1></FOO></OFX>",
    )
    warnings = by_name(parse(tmp_path, ofx1(body), "ofx"))["statements"]["warnings"]
    assert warnings == [
        "2 values outside the statements, lists and sign-on are not read",
        "1 end tags match no open element and were ignored",
    ]


def test_a_cut_off_file_keeps_what_it_has(tmp_path: Path) -> None:
    data = ofx1(statement(TWO)[: statement(TWO).index("<STMTTRN>\r\n<TRNTYPE>CREDIT") + 40])
    tables = by_name(parse(tmp_path, data, "ofx"))
    assert len(tables["transactions"]["rows"]) == 2
    assert tables["statements"]["warnings"] == [
        "the file ends before its elements are closed; it may be cut off"
    ]


@pytest.mark.parametrize(
    ("data", "name"),
    [
        (ofx1(statement(TWO)), "Café"),  # CHARSET:1252, a cp1252 byte
        (ofx1(statement(TWO), codec="utf-8"), "Café"),  # says 1252, is UTF-8: the bytes win
        (
            ofx1(statement(TWO.replace("Café", "€5")), charset="ISO-8859-1"),
            "€5",
        ),  # 8859-1 read as Windows-1252
        (ofx1(statement(TWO), charset="NONE"), "Café"),  # undeclared: detected
        (ofx1(statement(TWO.replace("Café", "Ćevapi")), charset="1250", codec="cp1250"), "Ćevapi"),
    ],
)
def test_the_encoding_of_ofx_1(tmp_path: Path, data: bytes, name: str) -> None:
    assert by_name(parse(tmp_path, data, "ofx"))["transactions"]["rows"][0]["NAME"] == name


def test_the_encoding_of_ofx_2_and_byte_order_marks(tmp_path: Path) -> None:
    xml = '<?xml version="1.0" encoding="windows-1252"?>' + statement(TWO)
    assert by_name(parse(tmp_path, xml.encode("cp1252"), "ofx"))["transactions"]["rows"][0]["NAME"] == "Café"
    data = ("﻿" + statement(TWO)).encode("utf-16-le")
    tables = by_name(parse(tmp_path, data, "ofx", encoding="utf-16-le"))
    assert tables["transactions"]["rows"][0]["NAME"] == "Café"


def test_an_unknown_character_set_is_refused(tmp_path: Path) -> None:
    error = fails(tmp_path, ofx1(statement(TWO), charset="KLINGON"), "ofx")
    assert error.reason == UNKNOWN_ENCODING


@pytest.mark.parametrize("padding", [300, 4000])  # the first non-ASCII byte past 4 KiB and past 64 KiB
def test_a_plain_ascii_start_does_not_make_the_file_utf_8(tmp_path: Path, padding: int) -> None:
    filler = "<STMTTRN>\r\n<TRNTYPE>DEBIT\r\n<TRNAMT>-1.00\r\n</STMTTRN>\r\n" * padding
    tables = by_name(parse(tmp_path, ofx1(statement(filler + TWO)), "ofx"))
    assert tables["transactions"]["rows"][padding]["NAME"] == "Café"
    assert tables["statements"]["warnings"] == []


def test_a_self_closing_tag_is_an_empty_element(tmp_path: Path) -> None:
    txn = "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><MEMO/><NAME>Shop</NAME><TRNAMT>-1</TRNAMT></STMTTRN>"
    (txn_row,) = rows(by_name(parse(tmp_path, statement(txn).encode(), "ofx"))["transactions"])
    assert {k: v for k, v in txn_row.items() if k != LOC} == {
        "_parent_row": "1",
        "TRNTYPE": "DEBIT",
        "NAME": "Shop",
        "TRNAMT": "-1",
    }


def test_tokens_split_across_reads_give_the_same_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole = parse(tmp_path, ofx1(statement(TWO)), "ofx")
    monkeypatch.setattr(ofx, "CHUNK", 7)
    assert parse(tmp_path, ofx1(statement(TWO)), "ofx") == whole


def test_ofx_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert (
        fails(tmp_path, ofx1(statement(TWO)), "ofx", parser=BankParser(max_depth=5)).reason
        == STRUCTURE_TOO_COMPLEX
    )
    monkeypatch.setattr(ofx, "MAX_RECORD_VALUES", 3)
    assert fails(tmp_path, ofx1(statement(TWO)), "ofx").reason == STRUCTURE_TOO_COMPLEX
    monkeypatch.setattr(ofx, "MAX_RECORD_VALUES", 1000)
    monkeypatch.setattr(ofx, "MAX_TOKEN", 40)
    error = fails(tmp_path, ofx1(statement(TWO.replace("Café", "x" * 50))), "ofx")
    assert error.reason == CORRUPT_FILE and "longer than 40 characters" in str(error)


def test_an_ofx_file_without_statements_holds_no_tables(tmp_path: Path) -> None:
    error = fails(tmp_path, ofx1("<OFX></OFX>"), "ofx")
    assert error.reason == NO_TABLES_FOUND and "no statements" in str(error)


# ================================================================================================== QIF
def qif(*lines: str, codec: str = "cp1252") -> bytes:
    return "".join(line + "\r\n" for line in lines).encode(codec)


def test_qif_transactions_and_splits(tmp_path: Path) -> None:
    data = qif(
        "!Type:Bank",
        "D3/ 5'24",
        "T-12.50",
        "N1042",
        "PCafé Bleu",
        "MCoffee",
        "LFood",
        "^",
        "D3/ 8'24",
        "T-250.00",
        "PMill Lane",
        "A22 Mill Lane",
        "ASpringfield",
        "SRent",
        "EMarch",
        "$-200.00",
        "SUtilities",
        "$-50.00",
        "^",
    )
    tables = by_name(parse(tmp_path, data, "qif"))
    assert list(tables) == ["transactions", "transaction splits"]
    assert rows(tables["transactions"]) == [
        {"_type": "Bank", "date": "3/ 5'24", "amount": "-12.50", "number": "1042", "payee": "Café Bleu",
         "memo": "Coffee", "category": "Food", LOC: "line=2"},
        {"_type": "Bank", "date": "3/ 8'24", "amount": "-250.00", "payee": "Mill Lane",
         "address": "22 Mill Lane\nSpringfield", LOC: "line=9"},
    ]  # fmt: skip
    splits = tables["transaction splits"]
    assert splits["locator"] == {"path": "!Type/S", "parent": "transactions"}
    assert rows(splits) == [
        {"_parent_row": "2", "category": "Rent", "memo": "March", "amount": "-200.00", LOC: "line=14"},
        {"_parent_row": "2", "category": "Utilities", "amount": "-50.00", LOC: "line=17"},
    ]


def test_a_split_field_seen_twice_starts_a_new_split(tmp_path: Path) -> None:
    data = qif("!Type:CCard", "T-15", "$-10", "EA", "$-5", "EB", "EC", "^")
    splits = by_name(parse(tmp_path, data, "qif"))["transaction splits"]
    assert [(r["amount"], r["memo"]) for r in splits["rows"]] == [("-10", "A"), ("-5", "B"), (None, "C")]


def test_flags_keep_their_letter(tmp_path: Path) -> None:
    data = qif("!Type:Cat", "NFood", "E", "T", "^", "NSalary", "I", "^", "!Type:Bank", "T-1", "F", "C", "^")
    tables = by_name(parse(tmp_path, data, "qif"))
    assert rows(tables["categories"]) == [
        {"name": "Food", "expense category": "E", "tax related": "T", LOC: "line=2"},
        {"name": "Salary", "income category": "I", LOC: "line=6"},
    ]
    assert rows(tables["transactions"])[0] == {
        "_type": "Bank",
        "amount": "-1",
        "reimbursable": "F",
        LOC: "line=10",
    }


def test_transactions_hang_from_the_account_before_them(tmp_path: Path) -> None:
    data = qif(
        "!Type:Bank",
        "T-1",
        "^",  # before any account: no parent
        "!Option:AutoSwitch",
        "!Account",
        "NChecking",
        "TBank",
        "^",
        "NSavings",
        "TBank",
        "^",
        "!Clear:AutoSwitch",
        "!Type:Bank",
        "T-2",
        "^",  # the listed accounts are a list, not the account of what follows
        "!Account",
        "NChecking",
        "TBank",
        "^",
        "!Type:Bank",
        "T-3",
        "^",
        "!Type:Invst",
        "NBuy",
        "YIndex Fund",
        "Q3",
        "^",
    )
    tables = by_name(parse(tmp_path, data, "qif"))
    assert [r["name"] for r in tables["accounts"]["rows"]] == ["Checking", "Savings", "Checking"]
    assert [(r["_parent_row"], r["amount"]) for r in tables["transactions"]["rows"]] == [
        (None, "-1"),
        (None, "-2"),
        ("3", "-3"),
    ]
    assert rows(tables["investment transactions"]) == [
        {"_parent_row": "3", "action": "Buy", "security": "Index Fund", "quantity": "3", LOC: "line=24"}
    ]


def test_lists_prices_memorized_and_unknown_types(tmp_path: Path) -> None:
    data = qif(
        "!Type:Memorized",
        "KC",
        "PRent",
        "T-500",
        "SRent",
        "$-500",
        "^",
        "!Type:Class",
        "NRetail",
        "^",
        "!Type:Prices",
        '"EXF",172.00," 3/31\'24",x',
        "^",
        "!Type:Bud",
        "NFood",
        "Z1",
        "^",
    )
    tables = by_name(parse(tmp_path, data, "qif"))
    assert list(tables) == [
        "memorized transactions",
        "memorized transaction splits",
        "classes",
        "prices",
        "bud",
    ]
    assert rows(tables["memorized transactions"])[0]["memorized type"] == "C"
    assert rows(tables["memorized transaction splits"])[0]["_parent_row"] == "1"
    assert rows(tables["prices"]) == [
        {"symbol": "EXF", "price": "172.00", "date": " 3/31'24", "field 4": "x", LOC: "line=12"}
    ]
    assert rows(tables["bud"]) == [{"field N": "Food", "field Z": "1", LOC: "line=15"}]


def test_header_casing_and_a_last_record_without_its_caret(tmp_path: Path) -> None:
    tables = by_name(parse(tmp_path, qif("!type:bank  ", "T-1", "^", "!TYPE:CCARD", "T-2"), "qif"))
    assert [(r["_type"], r["amount"]) for r in tables["transactions"]["rows"]] == [
        ("bank", "-1"),
        ("CCARD", "-2"),
    ]


def test_lines_before_any_header_are_quarantined(tmp_path: Path) -> None:
    tables = by_name(parse(tmp_path, qif("D3/1'24", "T-1", "!Type:Bank", "T-2", "^"), "qif"))
    assert list(tables) == ["transactions", "quarantined rows"]
    assert rows(tables["quarantined rows"]) == [
        {"line": "D3/1'24", LOC: "line=1"},
        {"line": "T-1", LOC: "line=2"},
    ]
    assert tables["transactions"]["warnings"] == [
        "2 lines come before any header line (!Type:…); they are kept in quarantined rows"
    ]


def test_qif_encodings(tmp_path: Path) -> None:
    (table,) = parse(tmp_path, qif("!Type:Bank", "PMüller – Köln", "^"), "qif")
    assert table["rows"][0]["payee"] == "Müller – Köln"
    (table,) = parse(tmp_path, b"\xef\xbb\xbf!Type:Bank\nPCaf\xc3\xa9\n^\n", "qif")
    assert table["rows"][0]["payee"] == "Café"
    (table,) = parse(tmp_path, b"!Type:Bank\nPA\xffB\n^\n", "qif", encoding="utf-8")
    assert table["rows"][0]["payee"] == "A�B"
    assert table["warnings"] == ["1 bytes could not be read as text in the file's encoding and were replaced"]


def test_qif_refusals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    error = fails(tmp_path, qif("!Type:Bank", "^"), "qif")
    assert error.reason == NO_TABLES_FOUND and "no records" in str(error)
    monkeypatch.setattr(textio, "MAX_LINE", 10)
    error = fails(tmp_path, qif("!Type:Bank", "P" + "x" * 10, "^"), "qif")
    assert error.reason == CORRUPT_FILE and "longer than 10 characters" in str(error)


# ================================================================================================= MT940
def mt(*lines: str, end: str = "\r\n") -> bytes:
    return "".join(line + end for line in lines).encode("latin-1")


MESSAGE = (
    ":20:STMT1",
    ":25:DE89370400440532013000",
    ":28C:00031/001",
    ":60F:C240301EUR1000,00",
    ":61:2403050305D12,50NMSCNONREF//BK1",
    "Card payment",
    ":86:Cafe Bleu",
    "Berlin",
    ":61:240310C100,00NTRFPAY-3",
    ":62F:C240331EUR1087,50",
    ":86:End of statement",
)


def test_mt940_statements_and_statement_lines(tmp_path: Path) -> None:
    data = mt("{1:F01BANKDEFFAXXX0000000000}{2:O940BANKDEFFAXXXN}{3:{108:REF}}{4:", *MESSAGE, "-}{5:{CHK:1}}")
    tables = by_name(parse(tmp_path, data, "mt940"))
    assert list(tables) == ["statements", "transactions"]
    assert rows(tables["statements"]) == [
        {
            "basic header": "F01BANKDEFFAXXX0000000000",
            "application header": "O940BANKDEFFAXXXN",
            "user header": "{108:REF}",
            "transaction reference": "STMT1",
            "account": "DE89370400440532013000",
            "statement number": "00031/001",
            "opening balance mark": "C",
            "opening balance date": "240301",
            "opening balance currency": "EUR",
            "opening balance amount": "1000,00",
            "closing balance mark": "C",
            "closing balance date": "240331",
            "closing balance currency": "EUR",
            "closing balance amount": "1087,50",
            "information": "End of statement",
            "trailer": "{CHK:1}",
            LOC: "line=1",
        }
    ]
    assert rows(tables["transactions"]) == [
        {"_parent_row": "1", "value date": "240305", "entry date": "0305", "mark": "D", "amount": "12,50",
         "transaction type": "NMSC", "reference": "NONREF", "bank reference": "BK1",
         "supplementary details": "Card payment", "information": "Cafe Bleu\nBerlin", LOC: "line=6"},
        {"_parent_row": "1", "value date": "240310", "mark": "C", "amount": "100,00", "transaction type": "NTRF",
         "reference": "PAY-3", LOC: "line=10"},
    ]  # fmt: skip


def test_plain_exports_with_a_preamble_and_dash_separators(tmp_path: Path) -> None:
    second = [line.replace("STMT1", "STMT2") for line in MESSAGE[:5]]
    data = mt("ABNANL2A", "940", *MESSAGE, "-", *second, "-", end="\n")
    tables = by_name(parse(tmp_path, data, "mt940"))
    statements = tables["statements"]["rows"]
    assert [(r["transaction reference"], r["preamble"], r[LOC]) for r in statements] == [
        ("STMT1", "ABNANL2A\n940", "line=3"),
        ("STMT2", None, "line=15"),
    ]
    assert [r["_parent_row"] for r in tables["transactions"]["rows"]] == ["1", "1", "2"]


def test_a_new_reference_starts_the_next_message(tmp_path: Path) -> None:
    data = mt(*MESSAGE, *MESSAGE[:4])
    assert len(by_name(parse(tmp_path, data, "mt940"))["statements"]["rows"]) == 2


@pytest.mark.parametrize(
    ("line", "parts"),
    [
        ("240305RC12,50NTRFREF/WITH/SLASH", {"mark": "RC", "reference": "REF/WITH/SLASH"}),
        (
            "2403050306RDR1,NCHGNONREF//X",
            {"entry date": "0306", "mark": "RD", "funds code": "R", "amount": "1,"},
        ),
        ("240305D0,99S103", {"mark": "D", "transaction type": "S103"}),
    ],
)
def test_statement_line_parts(tmp_path: Path, line: str, parts: dict[str, str]) -> None:
    data = mt(":20:R", f":61:{line}")
    (txn,) = rows(by_name(parse(tmp_path, data, "mt940"))["transactions"])
    assert {k: txn.get(k) for k in parts} == parts and txn["value date"] == "240305"


def test_lines_and_balances_without_swift_layout_are_kept_whole(tmp_path: Path) -> None:
    data = mt(
        ":20:R",
        ":60F:C2403EUR1,00",
        ":61:not a statement line",
        ":13D:2403311200+0100",
        ":60M:C240301EUR2,00",
    )
    tables = by_name(parse(tmp_path, data, "mt940"))
    (stmt,) = rows(tables["statements"])
    assert stmt["opening balance"] == "C2403EUR1,00"
    assert stmt["tag 13D"] == "2403311200+0100"
    assert stmt["intermediate opening balance amount"] == "2,00"
    assert rows(tables["transactions"])[0]["statement line"] == "not a statement line"
    assert tables["statements"]["warnings"] == [
        "2 statement lines or balances do not have SWIFT's layout; they are kept whole"
    ]


def test_lines_after_the_last_statement_are_counted(tmp_path: Path) -> None:
    tables = by_name(parse(tmp_path, mt(*MESSAGE, "-", "trailing text"), "mt940"))
    assert tables["statements"]["warnings"] == ["1 lines after the last statement are not read"]


def test_mt940_refusals(tmp_path: Path) -> None:
    error = fails(tmp_path, mt("ABNANL2A", "940"), "mt940")
    assert error.reason == NO_TABLES_FOUND and "no statements" in str(error)


# ================================================================================================= CAMT
def camt_doc(
    statements: str, *, ns: str = "urn:iso:std:iso:20022:tech:xsd:camt.053.001.02", head: str = ""
) -> bytes:
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>{head}<Document xmlns="{ns}"><BkToCstmrStmt>'
        f"<GrpHdr><MsgId>M1</MsgId></GrpHdr>{statements}</BkToCstmrStmt></Document>"
    ).encode()


STMT = (
    "<Stmt><Id>S1</Id><Acct><Id><IBAN>DE89</IBAN></Id><Ownr><Nm>Müller &amp; Söhne</Nm></Ownr></Acct>"
    '<Bal><Tp><CdOrPrtry><Cd>OPBD</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">1000.00</Amt><CdtDbtInd>CRDT</CdtDbtInd></Bal>'
    '<Ntry><Amt Ccy="EUR">12.50</Amt><CdtDbtInd>DBIT</CdtDbtInd><BookgDt><Dt>2024-03-05</Dt></BookgDt>'
    "<NtryDtls><Btch><NbOfTxs>2</NbOfTxs></Btch><TxDtls><RmtInf><Ustrd>a</Ustrd><Ustrd>b</Ustrd></RmtInf></TxDtls>"
    "<TxDtls><RltdPties><Cdtr><Nm>Café</Nm></Cdtr></RltdPties></TxDtls></NtryDtls></Ntry>"
    '<Ntry><Amt Ccy="EUR">5.00</Amt><CdtDbtInd>CRDT</CdtDbtInd></Ntry></Stmt>'
)


def test_camt_statements_balances_entries_and_details(tmp_path: Path) -> None:
    tables = by_name(parse(tmp_path, camt_doc(STMT), "camt053"))
    assert list(tables) == ["statements", "balances", "transactions", "transaction details", "group header"]
    assert rows(tables["statements"]) == [
        {
            "Id": "S1",
            "Acct/Id/IBAN": "DE89",
            "Acct/Ownr/Nm": "Müller & Söhne",
            LOC: "path=/Document/BkToCstmrStmt[1]/Stmt[1]",
        }
    ]
    assert rows(tables["balances"])[0] == {
        "_parent_row": "1",
        "Tp/CdOrPrtry/Cd": "OPBD",
        "Amt/@Ccy": "EUR",
        "Amt": "1000.00",
        "CdtDbtInd": "CRDT",
        LOC: "path=/Document/BkToCstmrStmt[1]/Stmt[1]/Bal[1]",
    }
    entries = tables["transactions"]
    assert entries["locator"] == {"path": "Stmt/Ntry", "parent": "statements"}
    assert [(r["Amt"], r["CdtDbtInd"], r["NtryDtls/Btch/NbOfTxs"]) for r in entries["rows"]] == [
        ("12.50", "DBIT", "2"),
        ("5.00", "CRDT", None),
    ]
    details = tables["transaction details"]
    assert details["locator"] == {"path": "Stmt/Ntry/NtryDtls/TxDtls", "parent": "transactions"}
    entry = "path=/Document/BkToCstmrStmt[1]/Stmt[1]/Ntry[1]/NtryDtls[1]"
    assert rows(details) == [
        {"_parent_row": "1", "RmtInf/Ustrd": "a\nb", LOC: f"{entry}/TxDtls[1]"},
        {"_parent_row": "1", "RltdPties/Cdtr/Nm": "Café", LOC: f"{entry}/TxDtls[2]"},
    ]
    assert rows(tables["group header"]) == [{"MsgId": "M1", LOC: "path=/Document/BkToCstmrStmt[1]/GrpHdr[1]"}]


@pytest.mark.parametrize("ns", ["urn:iso:std:iso:20022:tech:xsd:camt.053.001.08", ""])
def test_any_camt_version_reads_the_same(tmp_path: Path, ns: str) -> None:
    base = parse(tmp_path, camt_doc(STMT), "camt053")
    data = (
        camt_doc(STMT, ns=ns)
        if ns
        else camt_doc(STMT).replace(b' xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02"', b"")
    )
    assert parse(tmp_path, data, "camt053") == base


def test_values_outside_the_statements_are_counted(tmp_path: Path) -> None:
    """``xsi:schemaLocation`` on the document is not data and not counted; supplementary data is."""
    data = camt_doc(STMT + "<SplmtryData><Envlp><X>1</X><Y>2</Y></Envlp></SplmtryData>").replace(
        b'camt.053.001.02">',
        b'camt.053.001.02" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:schemaLocation="urn:x x.xsd">',
        1,
    )
    tables = by_name(parse(tmp_path, data, "camt053"))
    assert tables["statements"]["warnings"] == [
        "2 values outside the statements and the group header are not read"
    ]


def test_camt_byte_order_marks(tmp_path: Path) -> None:
    base = parse(tmp_path, camt_doc(STMT), "camt053")
    assert parse(tmp_path, b"\xef\xbb\xbf" + camt_doc(STMT), "camt053") == base
    assert parse(tmp_path, b"\xef\xbb\xbf" + camt_doc(STMT), "camt053", encoding="utf-8-sig") == base


def test_camt_refusals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    unsafe = camt_doc(STMT, head='<!DOCTYPE Document [<!ENTITY x "y">]>')
    assert fails(tmp_path, unsafe, "camt053").reason == UNSAFE_XML
    error = fails(tmp_path, camt_doc(STMT)[:-20], "camt053")
    assert error.reason == CORRUPT_FILE and "not well-formed XML at line 1" in str(error)
    empty = b'<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02"><BkToCstmrStmt/></Document>'
    assert fails(tmp_path, empty, "camt053").reason == NO_TABLES_FOUND
    assert (
        fails(tmp_path, camt_doc(STMT), "camt053", parser=BankParser(max_depth=5)).reason
        == STRUCTURE_TOO_COMPLEX
    )
    monkeypatch.setattr(camt, "MAX_RECORD_VALUES", 2)
    assert fails(tmp_path, camt_doc(STMT), "camt053").reason == STRUCTURE_TOO_COMPLEX


# ============================================================================================ routing, corpus
@pytest.mark.parametrize("fmt", ["ofx", "qif", "mt940", "camt053"])
def test_bank_files_go_to_the_bank_parser(fmt: str) -> None:
    chosen = default_registry().choose(SniffResult(fmt, MIME[fmt]))
    assert chosen is not None and chosen.name == "bank"


def test_structured_still_reads_camt_if_asked() -> None:
    assert StructuredParser().detect(SniffResult("camt053", MIME["camt053"])) == 0.3
    assert BankParser().detect(SniffResult("xml", MIME["xml"])) == 0.0


CORPUS_FILES = sorted(p.name for p in CORPUS.glob("*") if p.suffix != ".json")


def test_the_corpus_has_every_format() -> None:
    assert CORPUS_FILES == [
        "abnamro.940",
        "camt053.xml",
        "investments.qfx",
        "quicken.qif",
        "statement.ofx",
        "statement.sta",
        "webconnect.qbo",
    ]


@pytest.mark.parametrize("name", CORPUS_FILES)
def test_corpus_snapshots(name: str, tmp_path: Path) -> None:
    """Sniff, route and parse each corpus file; compare with ``<file>.json``. ``DCS_UPDATE_GOLDEN=1`` rewrites the
    snapshots (review the diff)."""
    path = CORPUS / name
    data = path.read_bytes()
    sniffed = sniff(BytesSource(data), extension_of(path.name))
    parser = default_registry().choose(sniffed)
    assert parser is not None and parser.name == "bank"
    local = tmp_path / "input"
    local.write_bytes(data)
    got = snapshot(parser.parse(ParseSource(local, sniffed)))
    golden = path.with_name(path.name + ".json")
    if os.environ.get("DCS_UPDATE_GOLDEN"):
        golden.write_text(json.dumps(got, ensure_ascii=False, indent=2) + NL, encoding="utf-8", newline=NL)
    assert got == json.loads(golden.read_text(encoding="utf-8"))
