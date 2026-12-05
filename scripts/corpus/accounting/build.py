"""Regenerates the accounting-export fixtures (P1-T6b) in services/parse_worker/tests/corpus/{tally,quickbooks}.

Usage: ``uv run python scripts/corpus/accounting/build.py``. Every name, number and amount is made up.

* ``tally/daybook.xml``: a day book as TallyPrime exports it with "Unicode" encoding (UTF-16 LE with a byte-order
  mark, CRLF lines): an item invoice, a receipt and a journal, with Hindi party names, Tally's ``&#4;`` marker, a
  user-defined field and empty lists, laid out as in Tally's own exports and sample payloads.
* ``tally/daybook.json``: the invoice and the receipt again, in TallyPrime's native JSON (JSONEX), rendered from the
  same description, so a test can check that both exports give the same tables.
* ``tally/masters.xml``: groups, ledgers, a stock item and a unit, exported as "ASCII" (non-ASCII as character
  references).
* ``quickbooks/books.iif``: a QuickBooks Desktop list and transaction export in Windows-1252.

Then refresh the snapshots: ``DCS_UPDATE_GOLDEN=1 uv run pytest services/parse_worker/tests/test_tally.py
services/parse_worker/tests/test_quickbooks.py -k corpus`` and review the diff.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape, quoteattr

CORPUS = Path(__file__).resolve().parents[3] / "services" / "parse_worker" / "tests" / "corpus"
NL = "\r\n"

# A Tally object: (TAG, {attributes}, [items]). An item is a leaf (TAG, text), a leaf with attributes
# (TAG, text, {attributes}), a value list (TAG.LIST, [values], type) or a record list item (TAG.LIST, [items]).
Item = tuple[Any, ...]


def leaf(tag: str, text: str, attrs: dict[str, str] | None = None) -> Item:
    return (tag, text, attrs or {})


def values(tag: str, items: list[str], kind: str = "String") -> Item:
    return (f"{tag}.LIST", items, kind)


def record(tag: str, *items: Item) -> Item:
    return (f"{tag}.LIST", list(items))


def udf(name: str, value: str, index: str) -> Item:
    return ("UDF", name, value, index)


AUDIT = values("OLDAUDITENTRYIDS", ["-1"], "Number")
PARTY = "राम ट्रेडर्स"

INVOICE: tuple[str, dict[str, str], list[Item]] = (
    "VOUCHER",
    {
        "REMOTEID": "6c1d3a52-0001-4b8e-9c55-000000000001",
        "VCHKEY": "6c1d3a52-0001-4b8e-9c55-000000000001-0000a8c1:00000008",
        "VCHTYPE": "Sales",
        "ACTION": "Create",
        "OBJVIEW": "Invoice Voucher View",
    },
    [
        values("ADDRESS", ["12, Mandi Road", "Indore"]),
        AUDIT,
        leaf("DATE", "20240401"),
        leaf("GUID", "6c1d3a52-0001-4b8e-9c55-000000000001"),
        leaf("STATENAME", "Madhya Pradesh"),
        leaf("NARRATION", "Rice, 200 Kg\r\nDelivered by road"),
        leaf("PARTYGSTIN", "23AAAAA0000A1Z5"),
        leaf("VOUCHERTYPENAME", "Sales"),
        leaf("PARTYLEDGERNAME", PARTY),
        leaf("VOUCHERNUMBER", "1"),
        leaf("BASICBUYERNAME", ""),
        leaf("GSTREGISTRATION", "Madhya Pradesh Registration", {"TAXTYPE": "GST", "TAXREGISTRATION": ""}),
        leaf("VCHGSTCLASS", "\x04 Not Applicable"),
        leaf("PERSISTEDVIEW", "Invoice Voucher View"),
        leaf("ISDELETED", "No"),
        leaf("ISINVOICE", "Yes"),
        leaf("EFFECTIVEDATE", "20240401"),
        record(
            "ALLINVENTORYENTRIES",
            leaf("STOCKITEMNAME", "Basmati Rice"),
            leaf("ISDEEMEDPOSITIVE", "No"),
            leaf("RATE", "50.00/Kg"),
            leaf("AMOUNT", "10000.00"),
            leaf("ACTUALQTY", " 200 Kg"),
            leaf("BILLEDQTY", " 200 Kg"),
            record(
                "BATCHALLOCATIONS",
                leaf("GODOWNNAME", "Main Location"),
                leaf("BATCHNAME", "Primary Batch"),
                leaf("AMOUNT", "10000.00"),
                leaf("ACTUALQTY", " 200 Kg"),
                leaf("BILLEDQTY", " 200 Kg"),
            ),
            record(
                "ACCOUNTINGALLOCATIONS",
                AUDIT,
                leaf("LEDGERNAME", "Sales"),
                leaf("ISDEEMEDPOSITIVE", "No"),
                leaf("AMOUNT", "10000.00"),
                record(
                    "CATEGORYALLOCATIONS",
                    leaf("CATEGORY", "Primary Cost Category"),
                    record(
                        "COSTCENTREALLOCATIONS", leaf("NAME", "Indore Branch"), leaf("AMOUNT", "10000.00")
                    ),
                ),
            ),
            record("RATEDETAILS", leaf("GSTRATEDUTYHEAD", "CGST")),
            record("RATEDETAILS", leaf("GSTRATEDUTYHEAD", "SGST/UTGST")),
        ),
        record(
            "LEDGERENTRIES",
            AUDIT,
            leaf("LEDGERNAME", PARTY),
            leaf("ISDEEMEDPOSITIVE", "Yes"),
            leaf("ISPARTYLEDGER", "Yes"),
            leaf("AMOUNT", "-10500.00"),
            record(
                "BILLALLOCATIONS", leaf("NAME", "1"), leaf("BILLTYPE", "New Ref"), leaf("AMOUNT", "-10500.00")
            ),
            record("BANKALLOCATIONS"),
        ),
        record(
            "LEDGERENTRIES",
            leaf("LEDGERNAME", "Output CGST"),
            leaf("ISDEEMEDPOSITIVE", "No"),
            leaf("AMOUNT", "250.00"),
        ),
        record(
            "LEDGERENTRIES",
            leaf("LEDGERNAME", "Output SGST"),
            leaf("ISDEEMEDPOSITIVE", "No"),
            leaf("AMOUNT", "250.00"),
        ),
        udf("VEHICLENO", "MP09 AB 1234", "1001"),
    ],
)

RECEIPT: tuple[str, dict[str, str], list[Item]] = (
    "VOUCHER",
    {
        "REMOTEID": "6c1d3a52-0001-4b8e-9c55-000000000002",
        "VCHKEY": "6c1d3a52-0001-4b8e-9c55-000000000002-0000a8d0:00000010",
        "VCHTYPE": "Receipt",
        "ACTION": "Create",
        "OBJVIEW": "Accounting Voucher View",
    },
    [
        leaf("DATE", "20240415"),
        leaf("GUID", "6c1d3a52-0001-4b8e-9c55-000000000002"),
        leaf("NARRATION", "Part payment, cheque 004512"),
        leaf("VOUCHERTYPENAME", "Receipt"),
        leaf("VOUCHERNUMBER", "1"),
        leaf("PARTYLEDGERNAME", PARTY),
        leaf("PERSISTEDVIEW", "Accounting Voucher View"),
        leaf("ISDELETED", "No"),
        record(
            "ALLLEDGERENTRIES",
            leaf("LEDGERNAME", PARTY),
            leaf("ISDEEMEDPOSITIVE", "No"),
            leaf("AMOUNT", "5000.00"),
            record(
                "BILLALLOCATIONS", leaf("NAME", "1"), leaf("BILLTYPE", "Agst Ref"), leaf("AMOUNT", "5000.00")
            ),
        ),
        record(
            "ALLLEDGERENTRIES",
            leaf("LEDGERNAME", "State Bank of India"),
            leaf("ISDEEMEDPOSITIVE", "Yes"),
            leaf("AMOUNT", "-5000.00"),
            record(
                "BANKALLOCATIONS",
                leaf("DATE", "20240415"),
                leaf("INSTRUMENTDATE", "20240414"),
                leaf("TRANSACTIONTYPE", "Cheque"),
                leaf("INSTRUMENTNUMBER", "004512"),
                leaf("AMOUNT", "-5000.00"),
            ),
        ),
    ],
)

JOURNAL: tuple[str, dict[str, str], list[Item]] = (
    "VOUCHER",
    {"REMOTEID": "6c1d3a52-0001-4b8e-9c55-000000000003", "VCHTYPE": "Journal", "ACTION": "Create"},
    [
        leaf("DATE", "20240331"),
        leaf("NARRATION", "Depreciation for 2023-24"),
        leaf("VOUCHERTYPENAME", "Journal"),
        leaf("VOUCHERNUMBER", "7"),
        leaf("ISCANCELLED", "No"),
        record(
            "ALLLEDGERENTRIES",
            leaf("LEDGERNAME", "Depreciation"),
            leaf("ISDEEMEDPOSITIVE", "Yes"),
            leaf("AMOUNT", "-150000.00"),
        ),
        record(
            "ALLLEDGERENTRIES",
            leaf("LEDGERNAME", "Plant & Machinery"),
            leaf("ISDEEMEDPOSITIVE", "No"),
            leaf("AMOUNT", "150000.00"),
        ),
    ],
)


def names(*items: str) -> Item:
    return record("LANGUAGENAME", values("NAME", list(items)), leaf("LANGUAGEID", " 1033"))


MASTERS: list[tuple[str, dict[str, str], list[Item]]] = [
    (
        "GROUP",
        {"NAME": "Current Assets", "RESERVEDNAME": "Current Assets"},
        [leaf("PARENT", "\x04 Primary"), names("Current Assets")],
    ),
    (
        "GROUP",
        {"NAME": "Sundry Debtors", "RESERVEDNAME": "Sundry Debtors"},
        [leaf("PARENT", "Current Assets"), leaf("ISBILLWISEON", "Yes"), names("Sundry Debtors")],
    ),
    (
        "LEDGER",
        {"NAME": PARTY, "RESERVEDNAME": ""},
        [
            values("ADDRESS", ["12, Mandi Road", "Indore"]),
            values("MAILINGNAME", ["Ram Traders"]),
            AUDIT,
            leaf("PARENT", "Sundry Debtors"),
            leaf("PARTYGSTIN", "23AAAAA0000A1Z5"),
            leaf("LEDSTATENAME", "Madhya Pradesh"),
            leaf("COUNTRYNAME", "India"),
            leaf("EMAIL", ""),
            leaf("ISBILLWISEON", "Yes"),
            leaf("OPENINGBALANCE", "-25000.00"),
            names(PARTY, "Ram Traders"),
        ],
    ),
    (
        "LEDGER",
        {"NAME": "State Bank of India", "RESERVEDNAME": ""},
        [
            leaf("PARENT", "Bank Accounts"),
            leaf("OPENINGBALANCE", "-100000.00"),
            names("State Bank of India", "SBI"),
        ],
    ),
    ("LEDGER", {"NAME": "Sales", "RESERVEDNAME": ""}, [leaf("PARENT", "Sales Accounts"), names("Sales")]),
    (
        "STOCKITEM",
        {"NAME": "Basmati Rice", "RESERVEDNAME": ""},
        [
            leaf("PARENT", "Grains"),
            leaf("GSTAPPLICABLE", "\x04 Applicable"),
            leaf("BASEUNITS", "Kg"),
            leaf("OPENINGBALANCE", " 1000 Kg"),
            leaf("OPENINGVALUE", "-50000.00"),
            leaf("OPENINGRATE", "50.00/Kg"),
            names("Basmati Rice", "चावल"),
        ],
    ),
    (
        "UNIT",
        {"NAME": "Kg", "RESERVEDNAME": ""},
        [leaf("NAME", "Kg"), leaf("ORIGINALNAME", "Kilograms"), leaf("ISSIMPLEUNIT", "Yes")],
    ),
]


# ------------------------------------------------------------------------------------------------------- XML
def text(value: str) -> str:
    """Element text as Tally writes it: markup escaped, control characters as character references."""
    out = escape(value)
    return "".join(f"&#{ord(c)};" if ord(c) < 0x20 else c for c in out)


def attributes(attrs: dict[str, str]) -> str:
    return "".join(f" {name}={quoteattr(value)}" for name, value in attrs.items())


def xml_items(items: list[Item], indent: str) -> list[str]:
    out: list[str] = []
    for item in items:
        if item[0] == "UDF":
            _, name, value, index = item
            out.append(
                f'{indent}<UDF:{name}.LIST DESC="`{name.title()}`" ISLIST="YES" TYPE="String" INDEX="{index}">'
            )
            out.append(f'{indent} <UDF:{name} DESC="`{name.title()}`">{text(value)}</UDF:{name}>')
            out.append(f"{indent}</UDF:{name}.LIST>")
        elif item[0].endswith(".LIST") and len(item) == 3:  # value list
            tag, items_, kind = item
            name = tag[: -len(".LIST")]
            out.append(f'{indent}<{tag} TYPE="{kind}">')
            out.extend(f"{indent} <{name}>{text(v)}</{name}>" for v in items_)
            out.append(f"{indent}</{tag}>")
        elif item[0].endswith(".LIST"):
            tag, inner = item
            if not inner:
                out.append(f"{indent}<{tag}>       </{tag}>")  # Tally writes empty lists like this
                continue
            out.append(f"{indent}<{tag}>")
            out.extend(xml_items(inner, indent + " "))
            out.append(f"{indent}</{tag}>")
        else:
            tag, value, attrs = item
            out.append(
                f"{indent}<{tag}{attributes(attrs)}>{text(value)}</{tag}>"
                if value or attrs
                else f"{indent}<{tag}/>"
            )
    return out


def envelope(report: str, objects: list[tuple[str, dict[str, str], list[Item]]]) -> str:
    lines = [
        "<ENVELOPE>",
        " <HEADER>",
        "  <TALLYREQUEST>Import Data</TALLYREQUEST>",
        " </HEADER>",
        " <BODY>",
        "  <IMPORTDATA>",
        "   <REQUESTDESC>",
        f"    <REPORTNAME>{report}</REPORTNAME>",
        "    <STATICVARIABLES>",
        "     <SVCURRENTCOMPANY>Arjun Traders</SVCURRENTCOMPANY>",
        "    </STATICVARIABLES>",
        "   </REQUESTDESC>",
        "   <REQUESTDATA>",
    ]
    for tag, attrs, items in objects:
        lines.append('    <TALLYMESSAGE xmlns:UDF="TallyUDF">')
        lines.append(f"     <{tag}{attributes(attrs)}>")
        lines.extend(xml_items(items, "      "))
        lines.append(f"     </{tag}>")
        lines.append("    </TALLYMESSAGE>")
    lines += ["   </REQUESTDATA>", "  </IMPORTDATA>", " </BODY>", "</ENVELOPE>", ""]
    return NL.join(lines)


# ------------------------------------------------------------------------------------------------------ JSON
def json_scalar(value: str) -> Any:
    return {"Yes": True, "No": False}.get(value, value)  # JSONEX writes logical fields as booleans


def json_items(items: list[Item]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in items:
        if item[0] == "UDF":
            _, name, value, index = item
            out[f"udf:{name.lower()}"] = [
                {"desc": f"`{name.title()}`", "is_list": True, "type": "String", "index": index},
                {"desc": f"`{name.title()}`", "value": value},
            ]
        elif item[0].endswith(".LIST") and len(item) == 3:
            tag, items_, kind = item
            head: dict[str, Any] = {"metadata": True, "type": kind} if kind == "String" else {"type": kind}
            out[tag[: -len(".LIST")].lower()] = [head, *items_]
        elif item[0].endswith(".LIST"):
            tag, inner = item
            out.setdefault(tag[: -len(".LIST")].lower(), []).append(json_items(inner))
        else:
            tag, value, attrs = item
            if attrs:
                out[tag.lower()] = {"value": value, **{k.lower(): v for k, v in attrs.items()}}
            else:
                out[tag.lower()] = json_scalar(value)
    return out


def jsonex(objects: list[tuple[str, dict[str, str], list[Item]]]) -> str:
    messages = []
    for tag, attrs, items in objects:
        metadata = {"type": tag.title(), **{k.lower(): v for k, v in attrs.items()}}
        messages.append({"metadata": metadata, **json_items(items)})
    doc = {
        "static_variables": [
            {"name": "svVchImportFormat", "value": "jsonex"},
            {"name": "svCurrentCompany", "value": "Arjun Traders"},
        ],
        "tallymessage": messages,
    }
    return json.dumps(doc, ensure_ascii=False, indent=2) + "\n"


# ------------------------------------------------------------------------------------------------------- IIF
IIF_LINES = [
    ["!HDR", "PROD", "VER", "REL", "IIFVER", "DATE", "TIME", "ACCNTNT", "ACCNTNTSPLITTIME"],
    ["HDR", "QuickBooks Pro", "Version 33.0D", "Release R5P", "1", "2024-07-31", "1722384000", "N", "0"],
    ["!ACCNT", "NAME", "REFNUM", "ACCNTTYPE", "OBAMOUNT", "DESC", "ACCNUM", ""],
    ["ACCNT", "Checking", "1", "BANK", "12500.00", "Main current account", "1000"],
    ["ACCNT", "Accounts Receivable", "2", "AR", "0.00", "", "1200"],
    ["ACCNT", "Sales", "3", "INC", "0.00", '"Sales - café & bakery"', "4000"],
    ["ACCNT", "VAT Payable", "4", "OCLIAB", "0.00", "VAT at 20 %", "2200"],
    ["ACCNT", "Office Supplies", "5", "EXP", "0.00", "Paper, toner (£)", "6100"],
    ["!CUST", "NAME", "BADDR1", "BADDR2", "EMAIL", "TERMS"],
    ["CUST", "Brightpath Agency", "1 King's Road", "London SW3", "accounts@example.com", "Net 30"],
    ["CUST", '"Müller & Söhne GmbH"', "Hauptstraße 5", "Köln", "", "Net 15"],
    ["!VEND", "NAME", "ADDR1", "TERMS"],
    ["VEND", "Office Supplies Ltd", "22 Mill Lane", "Due on receipt"],
    ["!INVITEM", "NAME", "INVITEMTYPE", "DESC", "PRICE", "ACCNT"],
    ["INVITEM", "Consulting", "SERV", "Consulting hour", "95.00", "Sales"],
    ["!TRNS", "TRNSID", "TRNSTYPE", "DATE", "ACCNT", "NAME", "AMOUNT", "DOCNUM", "MEMO"],
    [
        "!SPL",
        "SPLID",
        "TRNSTYPE",
        "DATE",
        "ACCNT",
        "NAME",
        "AMOUNT",
        "DOCNUM",
        "MEMO",
        "QNTY",
        "PRICE",
        "INVITEM",
    ],
    ["!ENDTRNS"],
    [
        "TRNS",
        "101",
        "INVOICE",
        "7/1/2024",
        "Accounts Receivable",
        "Brightpath Agency",
        "1140.00",
        "INV-1001",
        "July retainer",
    ],
    [
        "SPL",
        "102",
        "INVOICE",
        "7/1/2024",
        "Sales",
        "Brightpath Agency",
        "-950.00",
        "INV-1001",
        "Consulting",
        "-10",
        "95.00",
        "Consulting",
    ],
    [
        "SPL",
        "103",
        "INVOICE",
        "7/1/2024",
        "VAT Payable",
        "Brightpath Agency",
        "-190.00",
        "INV-1001",
        "VAT 20%",
    ],
    ["ENDTRNS"],
    [
        "TRNS",
        "104",
        "CHECK",
        "7/3/2024",
        "Checking",
        "Office Supplies Ltd",
        "-48.60",
        "1043",
        "Paper and toner, £48.60",
    ],
    ["SPL", "105", "CHECK", "7/3/2024", "Office Supplies", "Office Supplies Ltd", "48.60", "1043"],
    ["ENDTRNS"],
]


def main() -> int:
    tally = CORPUS / "tally"
    tally.mkdir(parents=True, exist_ok=True)
    (tally / "daybook.xml").write_bytes(
        ("﻿" + envelope("Vouchers", [INVOICE, RECEIPT, JOURNAL])).encode("utf-16-le")
    )
    (tally / "daybook.json").write_bytes(jsonex([INVOICE, RECEIPT]).encode("utf-8"))
    (tally / "masters.xml").write_bytes(envelope("All Masters", MASTERS).encode("ascii", "xmlcharrefreplace"))
    quickbooks = CORPUS / "quickbooks"
    quickbooks.mkdir(parents=True, exist_ok=True)
    iif = NL.join("\t".join(line) for line in IIF_LINES) + NL
    (quickbooks / "books.iif").write_bytes(iif.encode("cp1252"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
