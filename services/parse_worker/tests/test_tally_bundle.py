"""A bundle: one read of a Tally company, its exports in one ZIP (P5-T7b, ADR-0163). Its tables keep one name and its
rows one key from read to read, whatever months came with them."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Any

import pytest

from dcs_contracts.workflows import TALLY_BUNDLE
from parse_worker.contracts import (
    CORRUPT_FILE,
    NO_TABLES_FOUND,
    STRUCTURE_TOO_COMPLEX,
    UNSAFE_XML,
)
from parse_worker.formats import ParseError, ParseSource, default_registry, parse_to_bronze
from parse_worker.formats.base import SOURCE_LOCATOR
from parse_worker.formats.bronze import MAX_DATASET, dataset_name
from parse_worker.formats.tally import RESERVED_GROUPS, TallyParser, dataset_of
from parse_worker.sniff import ENCRYPTED, BytesSource, sniff
from parse_worker.testing import snapshot

COMPANY = "Asha Traders"


def export(*objects: str, company: str = COMPANY) -> bytes:
    messages = "".join(f'<TALLYMESSAGE xmlns:UDF="TallyUDF">{o}</TALLYMESSAGE>' for o in objects)
    text = (
        '<?xml version="1.0" encoding="UTF-16"?><ENVELOPE><HEADER><STATUS>1</STATUS></HEADER><BODY><IMPORTDATA>'
        f"<REQUESTDESC><STATICVARIABLES><SVCURRENTCOMPANY>{company}</SVCURRENTCOMPANY></STATICVARIABLES></REQUESTDESC>"
        f"<REQUESTDATA>{messages}</REQUESTDATA></IMPORTDATA></BODY></ENVELOPE>"
    )
    return text.encode("utf-16")


def bundle(members: dict[str, bytes], *, mimetype: str | None = TALLY_BUNDLE) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as made:
        if mimetype is not None:
            made.writestr("mimetype", mimetype, zipfile.ZIP_STORED)
        for name, data in members.items():
            made.writestr(name, data)
    return out.getvalue()


def group(name: str, parent: str, reserved: str = "") -> str:
    return f'<GROUP NAME="{name}" RESERVEDNAME="{reserved}"><PARENT>{parent}</PARENT></GROUP>'


def ledger(name: str, parent: str, more: str = "") -> str:
    return f'<LEDGER NAME="{name}" RESERVEDNAME=""><PARENT>{parent}</PARENT>{more}</LEDGER>'


def line(name: str, amount: str, inside: str = "", view: str = "ALLLEDGERENTRIES") -> str:
    return f"<{view}.LIST><LEDGERNAME>{name}</LEDGERNAME><AMOUNT>{amount}</AMOUNT>{inside}</{view}.LIST>"


def voucher(guid: str, day: str, *lines: str) -> str:
    return f'<VOUCHER REMOTEID="{guid}" VCHTYPE="Sales"><DATE>{day}</DATE><GUID>{guid}</GUID>{"".join(lines)}</VOUCHER>'


def read(tmp_path: Path, data: bytes, **limits: Any) -> list[dict[str, Any]]:
    sniffed = sniff(BytesSource(data), "zip")
    assert sniffed.format == "tally-bundle"
    path = tmp_path / "input"
    path.write_bytes(data)
    return snapshot(TallyParser(**limits).parse(ParseSource(path, sniffed)))


def tables(tmp_path: Path, data: bytes) -> dict[str, list[dict[str, Any]]]:
    return {
        t["dataset"]: [{k: v for k, v in row.items() if v is not None} for row in t["rows"]]
        for t in read(tmp_path, data)
    }


def refused(tmp_path: Path, data: bytes, **limits: Any) -> ParseError:
    with pytest.raises(ParseError) as caught:
        read(tmp_path, data, **limits)
    return caught.value


APRIL = export(
    voucher("g-1", "20240401", line("Cash", "-100"), line("Sales", "100")),
    voucher(
        "g-2", "20240402", line("Cash", "-5", "<BILLALLOCATIONS.LIST><NAME>7</NAME></BILLALLOCATIONS.LIST>")
    ),
)
MAY = export(voucher("g-3", "20240503", line("Cash", "-1")))
LEDGERS = export(ledger("Cash", "Cash-in-Hand", "<GUID>l-1</GUID>"), ledger("Ram &amp; Sons", "Dukaan"))
GROUPS = export(group("Dukaan", "Lenders"), group("Lenders", "Sundry Creditors"))


def test_the_months_of_a_read_are_one_table_each_with_one_name(tmp_path: Path) -> None:
    data = bundle(
        {
            "vouchers-2024-05-01.xml": MAY,
            "vouchers-2024-04-01.xml": APRIL,
            "masters-ledgers.xml": LEDGERS,
            "masters-groups.xml": GROUPS,
        }
    )
    found = read(tmp_path, data)
    assert [(t["name"], t["dataset"], t["key"]) for t in found] == [
        ("groups", "groups", ["_key"]),
        ("ledgers", "ledgers", ["_key"]),
        ("vouchers", "vouchers", ["_key"]),
        ("vouchers / ledger entries", "vouchers-ledger_entries", ["_key"]),
        (
            "vouchers / ledger entries / bill allocations",
            "vouchers-ledger_entries-bill_allocations",
            ["_key"],
        ),
    ]
    assert all(t["locator"]["company"] == COMPANY for t in found)
    rows = tables(tmp_path, data)
    assert [r["_key"] for r in rows["vouchers"]] == ["g-1", "g-2", "g-3"]
    assert [r[SOURCE_LOCATOR] for r in rows["vouchers"]] == [
        "file=vouchers-2024-04-01.xml,object=1",
        "file=vouchers-2024-04-01.xml,object=2",
        "file=vouchers-2024-05-01.xml,object=1",
    ]


def test_a_rows_key_is_tallys_own_and_its_place_beneath(tmp_path: Path) -> None:
    rows = tables(tmp_path, bundle({"vouchers-2024-04-01.xml": APRIL, "masters-ledgers.xml": LEDGERS}))
    # a GUID, else the name, which Tally keeps unique
    assert [r["_key"] for r in rows["ledgers"]] == ["l-1", "Ram & Sons"]
    assert [(r["_key"], r["_parent_key"], r["_parent_row"]) for r in rows["vouchers-ledger_entries"]] == [
        ("g-1/ledgerentries/1", "g-1", "1"),
        ("g-1/ledgerentries/2", "g-1", "1"),
        ("g-2/ledgerentries/1", "g-2", "2"),
    ]
    (bill,) = rows["vouchers-ledger_entries-bill_allocations"]
    assert (bill["_key"], bill["_parent_key"]) == (
        "g-2/ledgerentries/1/billallocations/1",
        "g-2/ledgerentries/1",
    )
    assert bill[SOURCE_LOCATOR] == (
        "file=vouchers-2024-04-01.xml,object=2,path=allledgerentries[1]/billallocations[1]"
    )


def test_a_voucher_in_its_other_view_keeps_its_lines_keys(tmp_path: Path) -> None:
    keys = []
    for view in ("ALLLEDGERENTRIES", "LEDGERENTRIES"):
        lines = (line("Cash", "-100", view=view), line("Sales", "100", view=view))
        rows = tables(tmp_path, bundle({"vouchers.xml": export(voucher("g-1", "20240401", *lines))}))
        keys.append([r["_key"] for r in rows["vouchers-ledger_entries"]])
    assert keys[0] == keys[1]
    # both lists in one voucher: still a key each
    both = voucher("g-1", "20240401", line("Cash", "-1"), line("Sales", "1", view="LEDGERENTRIES"))
    rows = tables(tmp_path, bundle({"vouchers.xml": export(both)}))
    assert [r["_key"] for r in rows["vouchers-ledger_entries"]] == [
        "g-1/ledgerentries/1",
        "g-1/ledgerentries/2",
    ]


def test_lists_that_hang_from_an_item_without_values_have_keys_apart(tmp_path: Path) -> None:
    zone = "<ZONE.LIST><TAX.LIST><RATE>{}</RATE></TAX.LIST></ZONE.LIST>"
    unit = f'<COMPANY NAME="Asha">{zone.format(5)}{zone.format(12)}</COMPANY>'
    rows = tables(tmp_path, bundle({"masters.xml": export(unit)}))
    (dataset,) = [d for d in rows if d != "companies"]
    assert [(r["_key"], r["_parent_key"]) for r in rows[dataset]] == [
        ("Asha/zone/1/tax/1", "Asha"),
        ("Asha/zone/2/tax/1", "Asha"),
    ]


def test_an_object_without_a_guid_or_a_name_has_no_key(tmp_path: Path) -> None:
    odd = "<ODDITY><COLOUR>red</COLOUR><PART.LIST><SIZE>1</SIZE></PART.LIST></ODDITY>"
    (first, second) = read(tmp_path, bundle({"masters.xml": export(odd, odd)}))
    assert (first["dataset"], first["key"], len(first["rows"])) == ("oddity", [], 2)
    assert (second["key"], "_parent_row" in second["columns"]) == ([], True)


def test_a_ledgers_group_is_the_nearest_of_tallys_own(tmp_path: Path) -> None:
    groups = export(
        group("Dukaan", "Lenders"),
        group("Lenders", "Udhaar"),
        group("Udhaar", "Current Liabilities", "Sundry Creditors"),  # one of Tally's, renamed
        group("Sundry Debtors", "Current Assets"),  # an export that does not say it is Tally's
        group("Ours", "&#4; Primary"),
        group("Round", "About"),
        group("About", "Round"),
    )
    parents = ["Dukaan", "udhaar", "Sundry Debtors", "Bank Accounts", "Ours", "Round", "Nowhere", ""]
    ledgers = export(*(ledger(f"L{i}", parent) for i, parent in enumerate(parents)))
    rows = tables(tmp_path, bundle({"masters-groups.xml": groups, "masters-ledgers.xml": ledgers}))
    assert [r.get("_group") for r in rows["ledgers"]] == [
        "Sundry Creditors",
        "Sundry Creditors",
        "Sundry Debtors",
        "Bank Accounts",
        None,
        None,
        None,
        None,
    ]
    assert len(RESERVED_GROUPS) == 28
    # a company that says it has no groups has Tally's own, and they need nobody to tell of them
    alone = tables(tmp_path, bundle({"masters-ledgers.xml": ledgers}))
    assert [r.get("_group") for r in alone["ledgers"]][2:4] == ["Sundry Debtors", "Bank Accounts"]


def centre(name: str, more: str = "") -> str:
    return f'<COSTCENTRE NAME="{name}" RESERVEDNAME=""><CATEGORY>Primary Cost Category</CATEGORY>{more}</COSTCENTRE>'


def test_the_people_of_a_payroll_are_no_cost_centres(tmp_path: Path) -> None:
    """ADR-0165: Tally keeps an employee as a cost centre, beside the branches and projects that are ones."""
    masters = export(
        centre("Pune Branch", "<FORPAYROLL>No</FORPAYROLL><ISEMPLOYEEGROUP>No</ISEMPLOYEEGROUP>"),
        centre("Project X"),
        centre("Drivers", "<FORPAYROLL>Yes</FORPAYROLL><ISEMPLOYEEGROUP>Yes</ISEMPLOYEEGROUP>"),
        centre("Ramesh", "<FORPAYROLL> yes </FORPAYROLL><PANNUMBER>ABCPR1234K</PANNUMBER>"),
    )
    rows = tables(tmp_path, bundle({"masters-cost-centres.xml": masters}))
    assert {name: [r["@name"] for r in found] for name, found in rows.items()} == {
        "cost_centres": ["Pune Branch", "Project X"],
        "employee_groups": ["Drivers"],
        "employees": ["Ramesh"],
    }
    assert rows["employees"][0]["_key"] == "Ramesh" and "pannumber" not in rows["cost_centres"][0]
    only_people = export(centre("Ramesh", "<FORPAYROLL>Yes</FORPAYROLL>"))
    assert set(tables(tmp_path, bundle({"masters-cost-centres.xml": only_people}))) == {"employees"}


def test_what_comes_twice_is_kept_once(tmp_path: Path) -> None:
    moved = export(
        voucher("g-1", "20240501", line("Cash", "-1")), ledger("Cash", "Cash-in-Hand", "<GUID>l-1</GUID>")
    )
    rows = tables(
        tmp_path,
        bundle({"masters-ledgers.xml": LEDGERS, "vouchers-04.xml": APRIL, "vouchers-05.xml": moved}),
    )
    assert [r["_key"] for r in rows["vouchers"]] == ["g-1", "g-2"]
    assert len(rows["vouchers-ledger_entries"]) == 3
    assert [r["_key"] for r in rows["ledgers"]] == ["l-1", "Ram & Sons"]


@pytest.mark.parametrize(
    ("name", "dataset"),
    [
        ("vouchers", "vouchers"),
        ("stock items", "stock_items"),
        ("vouchers / inventory entries / batch allocations", "vouchers-inventory_entries-batch_allocations"),
    ],
)
def test_a_tables_name_as_a_dataset(name: str, dataset: str) -> None:
    assert dataset_of(name) == dataset and dataset_name(dataset)


def test_names_that_lose_a_character_stay_apart() -> None:
    odd = ["udf:route", "udf route", "udf_route", "1099", "रंग", "vouchers / t001", "x" * 400, "x" * 401]
    made = [dataset_of(name) for name in odd]
    assert len(set(made)) == len(odd)
    assert all(dataset_name(name) and len(name) <= MAX_DATASET for name in made)


def test_a_bundle_that_unpacks_into_far_more_than_tally_writes_is_refused(tmp_path: Path) -> None:
    bomb = bundle({"a.xml": LEDGERS, "b.xml": bytes(65 << 20)})
    assert len(bomb) < 100_000
    said = refused(tmp_path, bomb)
    assert (said.reason, said.detail) == (
        STRUCTURE_TOO_COMPLEX,
        "a Tally bundle unpacks into far more than Tally writes",
    )


@pytest.mark.parametrize("codec", ["utf-16", "utf-16-le", "utf-8"])
def test_each_member_says_its_own_encoding(tmp_path: Path, codec: str) -> None:
    text = export(ledger("अर्जुन ट्रेडर्स", "Sundry Debtors")).decode("utf-16").replace(' encoding="UTF-16"', "")
    rows = tables(tmp_path, bundle({"a.xml": text.encode(codec), "b.xml": APRIL}))
    assert [r["_key"] for r in rows["ledgers"]] == ["अर्जुन ट्रेडर्स"] and len(rows["vouchers"]) == 2


def test_a_bundle_goes_to_the_tally_parser_and_into_bronze(tmp_path: Path) -> None:
    data = bundle({"masters-ledgers.xml": LEDGERS, "vouchers-04.xml": APRIL})
    sniffed = sniff(BytesSource(data), "zip")
    parser = default_registry().choose(sniffed)
    assert parser is not None and parser.name == "tally"
    (tmp_path / "input").write_bytes(data)
    out = tmp_path / "out"
    out.mkdir()
    datasets = parse_to_bronze(parser, ParseSource(tmp_path / "input", sniffed), out)
    assert [(d.dataset, d.key, d.parser) for d in datasets] == [
        ("ledgers", ["_key"], "tally/1"),
        ("vouchers", ["_key"], "tally/1"),
        ("vouchers-ledger_entries", ["_key"], "tally/1"),
        ("vouchers-ledger_entries-bill_allocations", ["_key"], "tally/1"),
    ]
    assert (out / "vouchers-ledger_entries" / "part-00000.parquet").is_file()


def test_another_zip_is_still_an_archive() -> None:
    assert sniff(BytesSource(bundle({"a.xml": LEDGERS}, mimetype=None)), "zip").format == "zip"
    assert sniff(BytesSource(bundle({"a.xml": LEDGERS}, mimetype="application/zip")), "zip").format == "zip"


@pytest.mark.parametrize(
    "name", ["../masters.xml", "Masters.XML", "a/b.xml", "masters.xlsx", ".xml", "a b.xml"]
)
def test_a_file_dcs_did_not_name_is_refused(tmp_path: Path, name: str) -> None:
    assert refused(tmp_path, bundle({name: LEDGERS})).reason == CORRUPT_FILE


def test_what_is_wrong_with_a_member_is_wrong_with_the_bundle(tmp_path: Path) -> None:
    bomb = b'<!DOCTYPE a [<!ENTITY b "c">]><ENVELOPE>&b;</ENVELOPE>'
    assert refused(tmp_path, bundle({"a.xml": bomb})).reason == UNSAFE_XML
    assert refused(tmp_path, bundle({"a.xml": LEDGERS[:-40]})).reason == CORRUPT_FILE
    assert refused(tmp_path, bundle({"a.xml": export()})).reason == NO_TABLES_FOUND
    assert refused(tmp_path, bundle({})).reason == NO_TABLES_FOUND
    other = export(ledger("Cash", "Cash-in-Hand"), company="Another Co")
    assert refused(tmp_path, bundle({"a.xml": LEDGERS, "b.xml": other})).reason == CORRUPT_FILE


def test_a_damaged_bundle(tmp_path: Path) -> None:
    whole = bundle({"a.xml": APRIL, "b.xml": MAY})
    at = whole.index(b"a.xml") + 40
    assert refused(tmp_path, whole[:at] + bytes(20) + whole[at + 20 :]).reason == CORRUPT_FILE


def test_too_many_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("parse_worker.formats.tally.MAX_MEMBERS", 1)
    assert refused(tmp_path, bundle({"a.xml": APRIL, "b.xml": MAY})).reason == STRUCTURE_TOO_COMPLEX


def test_a_locked_bundle_is_flagged_before_it_is_read() -> None:
    data = bytearray(bundle({"a.xml": APRIL}))
    for mark, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):  # the "encrypted" bit, in both headers
        at = data.rindex(mark)
        data[at + offset] |= 1
    found = sniff(BytesSource(bytes(data)), "zip")
    assert ENCRYPTED in found.flags
