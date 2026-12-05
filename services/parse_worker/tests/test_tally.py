"""Tally exports (P1-T6b, ADR-0026): XML and native JSON, the same tables from both; Tally's quirks; limits."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from typing import Any

import pytest

from parse_worker.contracts import (
    CORRUPT_FILE,
    NO_TABLES_FOUND,
    STRUCTURE_TOO_COMPLEX,
    TOO_MANY_COLUMNS,
    UNKNOWN_ENCODING,
    UNSAFE_XML,
    SniffResult,
)
from parse_worker.formats import ParseError, ParseSource, default_registry
from parse_worker.formats.base import SOURCE_LOCATOR
from parse_worker.formats.tally import TallyParser, _Shielded, restore, shield
from parse_worker.sniff import MIME, BytesSource, extension_of, sniff
from parse_worker.testing import snapshot

CORPUS = Path(__file__).parent / "corpus" / "tally"
NL = "\n"


def parse(
    tmp_path: Path,
    data: bytes,
    fmt: str = "tally-xml",
    *,
    encoding: str | None = None,
    parser: TallyParser | None = None,
) -> list[dict[str, Any]]:
    path = tmp_path / ("export.json" if fmt == "tally-json" else "export.xml")
    path.write_bytes(data)
    sniffed = SniffResult(fmt, MIME[fmt], path.suffix[1:], encoding)
    return snapshot((parser or TallyParser()).parse(ParseSource(path, sniffed)))


def by_name(tables: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {t["name"]: t for t in tables}


def rows(table: dict[str, Any]) -> list[dict[str, Any]]:
    return [{k: v for k, v in r.items() if v is not None} for r in table["rows"]]


def fails(tmp_path: Path, data: bytes, fmt: str = "tally-xml", **kw: Any) -> ParseError:
    with pytest.raises(ParseError) as caught:
        parse(tmp_path, data, fmt, **kw)
    return caught.value


def envelope(*objects: str, company: str = "Asha Traders") -> bytes:
    messages = "".join(f'<TALLYMESSAGE xmlns:UDF="TallyUDF">{o}</TALLYMESSAGE>' for o in objects)
    return (
        "<ENVELOPE><HEADER><TALLYREQUEST>Import Data</TALLYREQUEST></HEADER><BODY><IMPORTDATA><REQUESTDESC>"
        f"<REPORTNAME>Vouchers</REPORTNAME><STATICVARIABLES><SVCURRENTCOMPANY>{company}</SVCURRENTCOMPANY>"
        f"</STATICVARIABLES></REQUESTDESC><REQUESTDATA>{messages}</REQUESTDATA></IMPORTDATA></BODY></ENVELOPE>"
    ).encode()


# --------------------------------------------------------------------------------------------- XML: shape
VOUCHER = (
    '<VOUCHER REMOTEID="r-1" VCHTYPE="Sales" ACTION="Create">'
    '<ADDRESS.LIST TYPE="String"><ADDRESS>12, Mandi Road</ADDRESS><ADDRESS>Indore</ADDRESS></ADDRESS.LIST>'
    "<DATE>20240401</DATE><NARRATION></NARRATION><BASICBUYERNAME/>"
    '<GSTREGISTRATION TAXTYPE="GST" TAXREGISTRATION="">MP Registration</GSTREGISTRATION>'
    "<VCHGSTCLASS>&#4; Not Applicable</VCHGSTCLASS>"
    "<ALLLEDGERENTRIES.LIST><LEDGERNAME>Cash</LEDGERNAME><AMOUNT>-100.00</AMOUNT>"
    "<BILLALLOCATIONS.LIST><NAME>1</NAME><AMOUNT>-100.00</AMOUNT></BILLALLOCATIONS.LIST>"
    "<BANKALLOCATIONS.LIST>      </BANKALLOCATIONS.LIST></ALLLEDGERENTRIES.LIST>"
    "<LEDGERENTRIES.LIST><LEDGERNAME>Sales</LEDGERNAME><AMOUNT>100.00</AMOUNT></LEDGERENTRIES.LIST>"
    '<UDF:VEHICLENO.LIST DESC="`VehicleNo`" ISLIST="YES" TYPE="String" INDEX="1001">'
    '<UDF:VEHICLENO DESC="`VehicleNo`">MP09 AB 1234</UDF:VEHICLENO></UDF:VEHICLENO.LIST>'
    "</VOUCHER>"
)


def test_objects_become_tables_and_lists_child_tables(tmp_path: Path) -> None:
    tables = by_name(
        parse(tmp_path, envelope(VOUCHER, '<LEDGER NAME="Cash"><PARENT>Cash-in-Hand</PARENT></LEDGER>'))
    )
    assert list(tables) == [
        "vouchers",
        "vouchers / ledger entries",
        "vouchers / ledger entries / bill allocations",
        "ledgers",
    ]
    vouchers = tables["vouchers"]
    assert vouchers["locator"] == {"path": "voucher", "company": "Asha Traders"}
    assert vouchers["columns"] == [
        "@remoteid",
        "@vchtype",
        "@action",
        "address",
        "date",
        "gstregistration",
        "gstregistration.taxtype",
        "vchgstclass",
        "udf:vehicleno",
    ]
    (voucher,) = rows(vouchers)
    assert voucher == {
        "@remoteid": "r-1",
        "@vchtype": "Sales",
        "@action": "Create",
        "address": "12, Mandi Road\nIndore",  # a value list: one value per line
        "date": "20240401",  # empty fields (NARRATION, BASICBUYERNAME, TAXREGISTRATION) are not columns
        "gstregistration": "MP Registration",
        "gstregistration.taxtype": "GST",
        "vchgstclass": "\x04 Not Applicable",  # Tally's marker, kept although XML 1.0 forbids it
        "udf:vehicleno": "MP09 AB 1234",
        "__dcs_source_locator": "object=1",
    }
    entries = tables["vouchers / ledger entries"]
    assert entries["locator"] == {
        "path": "voucher/ledgerentries",
        "parent": "vouchers",
        "company": "Asha Traders",
    }
    assert rows(entries) == [
        {
            "_parent_row": "1",
            "_list": "allledgerentries",
            "ledgername": "Cash",
            "amount": "-100.00",
            "__dcs_source_locator": "object=1,path=allledgerentries[1]",
        },
        {
            "_parent_row": "1",
            "_list": "ledgerentries",
            "ledgername": "Sales",
            "amount": "100.00",
            "__dcs_source_locator": "object=1,path=ledgerentries[1]",
        },
    ]
    # The empty BANKALLOCATIONS list makes no table; the bill allocation points at its ledger entry.
    assert rows(tables["vouchers / ledger entries / bill allocations"]) == [
        {
            "_parent_row": "1",
            "name": "1",
            "amount": "-100.00",
            "__dcs_source_locator": "object=1,path=allledgerentries[1]/billallocations[1]",
        }
    ]
    assert rows(tables["ledgers"]) == [
        {"@name": "Cash", "parent": "Cash-in-Hand", "__dcs_source_locator": "object=2"}
    ]


def test_names_and_aliases_are_a_child_table_with_one_value_per_line(tmp_path: Path) -> None:
    ledger = (
        '<LEDGER NAME="Ram Traders" RESERVEDNAME=""><PARENT>Sundry Debtors</PARENT>'
        '<LANGUAGENAME.LIST><NAME.LIST TYPE="String"><NAME>Ram Traders</NAME><NAME>RT</NAME></NAME.LIST>'
        "<LANGUAGEID> 1033</LANGUAGEID></LANGUAGENAME.LIST></LEDGER>"
    )
    tables = by_name(parse(tmp_path, envelope(ledger)))
    assert rows(tables["ledgers / names"]) == [
        {
            "_parent_row": "1",
            "name": "Ram Traders\nRT",
            "languageid": " 1033",
            "__dcs_source_locator": "object=1,path=languagename[1]",
        }
    ]


def test_a_field_with_fields_is_flattened_and_a_repeated_field_keeps_every_value(tmp_path: Path) -> None:
    obj = (
        "<COMPANY><NAME>Asha</NAME><ADDRESS><LINE>1 Road</LINE><CITY>Pune</CITY></ADDRESS>"
        "<PHONE>1</PHONE><PHONE>2</PHONE><ZONE.LIST><TAX.LIST><RATE>5</RATE></TAX.LIST></ZONE.LIST></COMPANY>"
    )
    tables = by_name(parse(tmp_path, envelope(obj)))
    assert rows(tables["companies"]) == [
        {
            "name": "Asha",
            "address.line": "1 Road",
            "address.city": "Pune",
            "phone": "1\n2",
            "__dcs_source_locator": "object=1",
        }
    ]
    assert rows(tables["companies / zone / tax"]) == [
        {"_parent_row": "1", "rate": "5", "__dcs_source_locator": "object=1,path=zone[1]/tax[1]"}
    ]


def test_an_unknown_object_type_is_named_after_its_tag(tmp_path: Path) -> None:
    (table,) = parse(tmp_path, envelope("<EMPLOYEECATEGORY NAME='Staff'/>"))
    assert table["name"] == "employeecategory" and rows(table) == [
        {"@name": "Staff", "__dcs_source_locator": "object=1"}
    ]


def test_empty_objects_count_for_locators_but_give_no_rows(tmp_path: Path) -> None:
    (table,) = parse(tmp_path, envelope("<VOUCHER></VOUCHER>", "<VOUCHER><DATE>20240101</DATE></VOUCHER>"))
    assert rows(table) == [{"date": "20240101", "__dcs_source_locator": "object=2"}]


def test_an_http_collection_is_read_like_a_message(tmp_path: Path) -> None:
    data = (
        b"<ENVELOPE><BODY><DATA><COLLECTION><LEDGER NAME='Cash'/><LEDGER NAME='Bank'/></COLLECTION></DATA></BODY>"
        b"</ENVELOPE>"
    )
    (table,) = parse(tmp_path, data)
    assert [r["@name"] for r in rows(table)] == ["Cash", "Bank"] and "company" not in table["locator"]


def test_nothing_to_read(tmp_path: Path) -> None:
    err = fails(tmp_path, envelope())
    assert (err.reason, err.detail) == (NO_TABLES_FOUND, "the Tally export holds no masters or vouchers")
    assert fails(tmp_path, envelope("<VOUCHER/>")).reason == NO_TABLES_FOUND


# ------------------------------------------------------------------------------------- XML: Tally's bytes
def test_control_characters_survive_the_parser_and_private_use_text_is_exact() -> None:
    raw = "a&#4;b&#x1F;c\x07de&#xF8F0;f&#0;g&#xFFFE;h&#9;&#65;"
    shielded = shield(raw)
    assert "\x07" not in shielded and "&#4;" not in shielded
    # NUL, U+FFFE and U+FFFF are never characters a value can hold: U+FFFD stands in.
    assert restore(shielded.replace("&#9;", "\t").replace("&#65;", "A")) == "a\x04b\x1fc\x07def�g�h\tA"
    assert restore(None) is None and restore("plain") == "plain"


def test_a_reference_cut_by_a_read_boundary_is_shielded_whole() -> None:
    text = "<A>" + "x" * 13 + "&#4;y</A>"
    reader = _Shielded(io.StringIO("﻿" + text))
    out = ""
    while chunk := reader.read(16):
        out += chunk
    assert restore(out) == "<A>" + "x" * 13 + "\x04y</A>"


def test_ascii_export_with_character_references(tmp_path: Path) -> None:
    obj = "<LEDGER NAME='&#2352;&#2366;&#2350;'><PARENT>&#4; Primary</PARENT></LEDGER>"
    (table,) = parse(tmp_path, envelope(obj))
    assert rows(table)[0]["@name"] == "राम" and rows(table)[0]["parent"] == "\x04 Primary"


def test_raw_control_bytes_do_not_break_the_file(tmp_path: Path) -> None:
    (table,) = parse(tmp_path, envelope("<LEDGER NAME='Cash'><NOTE>a\x04b\x01</NOTE></LEDGER>"))
    assert rows(table)[0]["note"] == "a\x04b\x01"


@pytest.mark.parametrize(
    ("codec", "hint"), [("utf-16-le", "utf-16-le"), ("utf-16-be", "utf-16-be"), ("utf-8-sig", "utf-8-sig")]
)
def test_unicode_exports_with_a_byte_order_mark(tmp_path: Path, codec: str, hint: str) -> None:
    data = ("﻿" if codec != "utf-8-sig" else "") + envelope("<LEDGER NAME='राम ट्रेडर्स'/>").decode()
    (table,) = parse(tmp_path, data.encode(codec), encoding=hint)
    assert rows(table)[0]["@name"] == "राम ट्रेडर्स"


def test_a_declared_code_page_is_used_and_an_undeclared_one_detected(tmp_path: Path) -> None:
    body = envelope("<LEDGER NAME='Café Müller, Köln'><PARENT>Sundry Débiteurs</PARENT></LEDGER>").decode()
    declared = ('<?xml version="1.0" encoding="windows-1252"?>' + body).encode("cp1252")
    assert rows(parse(tmp_path, declared)[0])[0]["@name"] == "Café Müller, Köln"
    assert rows(parse(tmp_path, body.encode("cp1252"))[0])[0]["@name"] == "Café Müller, Köln"


def test_a_declared_utf16_without_a_byte_order_mark_is_not_believed(tmp_path: Path) -> None:
    data = b'<?xml version="1.0" encoding="UTF-16"?>' + envelope("<LEDGER NAME='Cash'/>")
    assert rows(parse(tmp_path, data)[0])[0]["@name"] == "Cash"


def test_undecodable_bytes_are_replaced_and_counted(tmp_path: Path) -> None:
    data = b'<?xml version="1.0" encoding="utf-8"?>' + envelope("<LEDGER NAME='Ca\xffsh'/>").replace(
        b"\xc3\xbf", b"\xff"
    )
    (table,) = parse(tmp_path, data)
    assert rows(table)[0]["@name"] == "Ca�sh"
    assert table["warnings"] == ["1 bytes could not be read as text in the file's encoding and were replaced"]


def test_an_unknown_declared_encoding(tmp_path: Path) -> None:
    err = fails(tmp_path, b'<?xml version="1.0" encoding="x-klingon"?>' + envelope())
    assert err.reason == UNKNOWN_ENCODING


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"<ENVELOPE><TALLYMESSAGE><VOUCHER><DATE>1</DATE></TALLYMESSAGE></ENVELOPE>", CORRUPT_FILE),
        (
            b'<!DOCTYPE x [<!ENTITY a "secret">]><ENVELOPE><TALLYMESSAGE><L N="&a;"/></TALLYMESSAGE></ENVELOPE>',
            UNSAFE_XML,
        ),
        (
            b"<ENVELOPE><TALLYMESSAGE><UDF:X>1</UDF:X></TALLYMESSAGE></ENVELOPE>",
            CORRUPT_FILE,
        ),  # unbound prefix
    ],
)
def test_broken_and_unsafe_xml(tmp_path: Path, data: bytes, reason: str) -> None:
    err = fails(tmp_path, data)
    assert err.reason == reason and "secret" not in err.detail and "DATE" not in err.detail


# ------------------------------------------------------------------------------------------------ limits
def test_limits(tmp_path: Path) -> None:
    deep = envelope("<VOUCHER>" + "<A>" * 6 + "1" + "</A>" * 6 + "</VOUCHER>")
    assert fails(tmp_path, deep, parser=TallyParser(max_depth=10)).reason == STRUCTURE_TOO_COMPLEX
    big = envelope("<VOUCHER>" + "<A>1</A>" * 20 + "</VOUCHER>")
    err = fails(tmp_path, big, parser=TallyParser(max_object_nodes=10))
    assert (err.reason, err.detail) == (STRUCTURE_TOO_COMPLEX, "a Tally object has more than 10 elements")
    wide = envelope("<VOUCHER>" + "".join(f"<F{i}>1</F{i}>" for i in range(5)) + "</VOUCHER>")
    assert fails(tmp_path, wide, parser=TallyParser(max_columns=3)).reason == TOO_MANY_COLUMNS
    many = envelope("<A1/>", "<A2 X='1'/>", "<A3 X='1'/>", "<A4 X='1'/>")
    assert fails(tmp_path, many, parser=TallyParser(max_tables=2)).reason == STRUCTURE_TOO_COMPLEX
    json_deep = json.dumps({"tallymessage": [{"metadata": {"type": "Voucher"}, "a": [[[[["x"]]]]]}]}).encode()
    assert (
        fails(tmp_path, json_deep, "tally-json", parser=TallyParser(max_depth=4)).reason
        == STRUCTURE_TOO_COMPLEX
    )
    json_big = json.dumps(
        {"tallymessage": [{"metadata": {"type": "Voucher"}, **{f"f{i}": "1" for i in range(20)}}]}
    ).encode()
    err = fails(tmp_path, json_big, "tally-json", parser=TallyParser(max_object_nodes=10))
    assert (err.reason, err.detail) == (STRUCTURE_TOO_COMPLEX, "a Tally object has more than 10 values")


def test_objects_are_let_go_once_read(tmp_path: Path) -> None:
    """Thousands of objects: each is emitted and dropped (the element tree never holds the whole file)."""
    objects = [f"<LEDGER NAME='L{i}'><PARENT>P</PARENT></LEDGER>" for i in range(3000)]
    (table,) = parse(tmp_path, envelope(*objects))
    assert len(table["rows"]) == 3000 and table["rows"][-1]["__dcs_source_locator"] == "object=3000"


# ------------------------------------------------------------------------------------------------------ JSON
def test_native_json_objects_metadata_and_value_lists(tmp_path: Path) -> None:
    doc = {
        "static_variables": [{"value": "Asha Traders", "name": "svCurrentCompany"}],
        "tallymessage": [
            {
                "metadata": {"type": "Ledger", "action": "create", "name": "Bank Of Baroda"},
                "name": "Bank Of Baroda",
                "parent": "Bank Accounts",
                "address": [{"metadata": True, "type": "String"}, "Line 1", "Line 2"],
                "isbillwiseon": False,
                "openingbalance": -1250.5,
                "creditlimit": 10,
                "gstregistration": {"value": "MP", "taxtype": "GST", "taxregistration": ""},
                "languagename": [
                    {"name": [{"type": "String"}, "Bank Of Baroda", "BoB"], "languageid": " 1033"}
                ],
                "tags": ["a", "b"],
                "mixed": [{"k": "1"}, "loose"],
                "gst": [{}],
                "udf:_udf_788538143": [
                    {"desc": "", "is_list": True, "type": "String", "index": "8990"},
                    {"desc": "", "value": "SM Travels"},
                ],
                "nothing": None,
            },
            {"name": "no metadata"},
            "not an object",
        ],
    }
    tables = by_name(parse(tmp_path, json.dumps(doc).encode(), "tally-json"))
    assert list(tables) == ["ledgers", "ledgers / names", "ledgers / mixed", "objects"]
    assert tables["ledgers"]["locator"] == {"path": "ledger", "company": "Asha Traders"}
    assert rows(tables["ledgers"]) == [
        {
            "@action": "create",
            "@name": "Bank Of Baroda",
            "name": "Bank Of Baroda",
            "parent": "Bank Accounts",
            "address": "Line 1\nLine 2",
            "isbillwiseon": "false",
            "openingbalance": "-1250.5",
            "creditlimit": "10",
            "gstregistration": "MP",
            "gstregistration.taxtype": "GST",
            "tags": "a\nb",
            "udf:_udf_788538143": "SM Travels",
            "__dcs_source_locator": "object=1",
        }
    ]
    assert rows(tables["ledgers / names"])[0]["name"] == "Bank Of Baroda\nBoB"
    assert [r["__dcs_source_locator"] for r in rows(tables["ledgers / mixed"])] == [
        "object=1,path=mixed[1]",
        "object=1,path=mixed[2]",
    ]
    assert rows(tables["objects"]) == [{"name": "no metadata", "__dcs_source_locator": "object=2"}]


def test_a_lone_tallymessage_object_anywhere_in_the_document(tmp_path: Path) -> None:
    doc = {"envelope": {"body": {"tallymessage": {"metadata": {"type": "Unit"}, "name": "Kg"}}}}
    (table,) = parse(tmp_path, json.dumps(doc).encode(), "tally-json")
    assert table["name"] == "units" and rows(table)[0]["name"] == "Kg" and "company" not in table["locator"]


def test_json_in_utf16_and_with_a_byte_order_mark(tmp_path: Path) -> None:
    doc = json.dumps({"tallymessage": [{"metadata": {"type": "Ledger"}, "name": "राम"}]}, ensure_ascii=False)
    for data, hint in [(("﻿" + doc).encode("utf-16-le"), "utf-16-le"), (doc.encode("utf-8-sig"), "utf-8-sig")]:
        (table,) = parse(tmp_path, data, "tally-json", encoding=hint)
        assert rows(table)[0]["name"] == "राम"


def test_broken_json(tmp_path: Path) -> None:
    err = fails(
        tmp_path, b'{"tallymessage": [{"metadata": {"type": "Ledger"}, "name": "secret"', "tally-json"
    )
    assert (err.reason, err.detail) == (CORRUPT_FILE, "not valid JSON (or cut off)")
    assert fails(tmp_path, b'{"tallymessage": []}', "tally-json").reason == NO_TABLES_FOUND


# ------------------------------------------------------------------------------------------ both formats
def test_the_xml_and_json_exports_give_the_same_tables(tmp_path: Path) -> None:
    """The corpus day book in both formats (rendered from one description): same tables, columns, locators and
    values; only yes/no differ, as each format writes them."""
    xml = by_name(parse(tmp_path, (CORPUS / "daybook.xml").read_bytes(), encoding="utf-16-le"))
    native = by_name(parse(tmp_path, (CORPUS / "daybook.json").read_bytes(), "tally-json"))
    assert list(native) == list(xml)
    yes_no = {"Yes": "true", "No": "false"}
    for name, table in native.items():
        shared = xml[name]["rows"][: len(table["rows"])]  # the XML day book has one more voucher
        kept = {*table["columns"], SOURCE_LOCATOR}
        expected = [{k: yes_no.get(v, v) for k, v in r.items() if k in kept} for r in shared]
        assert table["rows"] == expected, name
        assert [c for c in xml[name]["columns"] if c in table["columns"]] == table["columns"]


# ------------------------------------------------------------------------------------------ routing, corpus
def test_tally_files_go_to_the_tally_parser() -> None:
    registry = default_registry()
    for fmt in ("tally-xml", "tally-json"):
        chosen = registry.choose(SniffResult(fmt, MIME[fmt]))
        assert chosen is not None and chosen.name == "tally"
    assert TallyParser().detect(SniffResult("xml", MIME["xml"])) == 0.0


@pytest.mark.parametrize("name", ["daybook.xml", "daybook.json", "masters.xml"])
def test_corpus_snapshots(name: str, tmp_path: Path) -> None:
    """Sniff, route and parse each corpus export; compare with ``<file>.json``. ``DCS_UPDATE_GOLDEN=1`` rewrites
    the snapshots (review the diff)."""
    path = CORPUS / name
    data = path.read_bytes()
    sniffed = sniff(BytesSource(data), extension_of(path.name))
    parser = default_registry().choose(sniffed)
    assert parser is not None and parser.name == "tally"
    local = tmp_path / "input"
    local.write_bytes(data)
    got = snapshot(parser.parse(ParseSource(local, sniffed)))
    golden = path.with_name(path.name + ".json")
    if os.environ.get("DCS_UPDATE_GOLDEN"):
        golden.write_text(json.dumps(got, ensure_ascii=False, indent=2) + NL, encoding="utf-8", newline=NL)
    assert got == json.loads(golden.read_text(encoding="utf-8"))
