"""Semantic detectors, header hints and the PII class (control_api.semantics, ADR-0053). DuckDB in memory, no Docker."""

from __future__ import annotations

import random
from typing import Any

import duckdb
import pytest

from control_api import semantics as sem
from dcs_cbm.model import Pii

_ALNUM36 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def gstin(first14: str) -> str:
    total = 0
    for i, ch in enumerate(first14):
        p = _ALNUM36.index(ch) * (1 + i % 2)
        total += p // 36 + p % 36
    return first14 + _ALNUM36[(36 - total % 36) % 36]


def aadhaar(first11: str) -> str:
    c = 0
    for i, ch in enumerate(reversed(first11 + "0")):
        c = sem.VERHOEFF_D[c][sem.VERHOEFF_P[i % 8][int(ch)]]
    return first11 + str((0, 4, 3, 2, 1, 5, 6, 7, 8, 9)[c])


def passes(detector: sem.Detector, values: list[str]) -> list[bool]:
    sql = f"SELECT {detector.predicate('v')} FROM unnest($values) WITH ORDINALITY AS t(v, n) ORDER BY n"
    return [bool(r[0]) for r in duckdb.connect().execute(sql, {"values": values}).fetchall()]


def detector(semantic: str, *, gated: bool = False) -> sem.Detector:
    return next(d for d in sem.DETECTORS if d.semantic == semantic and bool(d.header) == gated)


rnd = random.Random(7)
AADHAAR = [
    aadhaar(str(rnd.randint(2, 9)) + "".join(str(rnd.randint(0, 9)) for _ in range(10))) for _ in range(3)
]

CASES: list[tuple[str, bool, list[str], list[str]]] = [
    (
        "gstin",
        False,
        ["27AAPFU0939F1ZV", "27aapfu0939f1zv", gstin("29ABCDE1234F1Z")],
        ["27AAPFU0939F1ZX", "27AAPFU0939F1Z"],
    ),
    ("pan", False, ["ABCPE1234F", "aaacr5055k"], ["ABCXE1234F", "ABCP1234F", "ABCPE12345"]),
    ("ifsc", False, ["SBIN0001234", "hdfc0abc123"], ["SBIN1001234", "SBIN000123"]),
    (
        "uuid",
        False,
        ["0b6f3c1e-2a4d-4e5f-8a9b-0c1d2e3f4a5b", "{0B6F3C1E-2A4D-4E5F-8A9B-0C1D2E3F4A5B}"],
        ["0b6f3c1e2a4d4e5f8a9b0c1d2e3f4a5b", "0b6f3c1e-2a4d"],
    ),
    (
        "email",
        False,
        ["asha@example.in", "A.B+tag@mail.co.uk", "o'neil@x.com"],
        ["asha@", "asha example.com"],
    ),
    (
        "url",
        False,
        ["https://example.com/a?b=1", "www.example.in", "HTTP://X.IO"],
        ["example.com", "http://"],
    ),
    (
        "ip_address",
        False,
        ["192.168.0.1", "8.8.8.8", "2001:0db8:85a3:0000:0000:8a2e:0370:7334", "fe80::1", "::1"],
        ["256.1.1.1", "1.2.3", "10:30:00", "2001:db8"],
    ),
    ("currency_code", False, ["INR", "USD", "EUR", "AED"], ["inr", "Rs", "XYZ", "INRS"]),
    (
        "aadhaar",
        False,
        [*AADHAAR, f"{AADHAAR[0][:4]} {AADHAAR[0][4:8]} {AADHAAR[0][8:]}"],
        [AADHAAR[0][:-1] + str((int(AADHAAR[0][-1]) + 1) % 10), "1" + AADHAAR[1][1:], AADHAAR[2][:-1]],
    ),
    ("bank_account", True, ["001234567890", "123456789", "123456789012345678"], ["12345678", "12345678A9"]),
    ("pin_code", True, ["560001", "110 001"], ["060001", "56001", "5600011"]),
    (
        "phone",
        False,
        [
            "+91 98765 43210",
            "9876543210",
            "09876543210",
            "919876543210",
            "+44 (0)20 7946 0000",
            "0044 20 7946 0000",
        ],
        ["12345", "5876543210", "1700000000", "+0123456789"],
    ),
    ("invoice_no", False, ["INV-2024-0001", "inv/23-24/0012", "BILL123"], ["INVENTORY", "INV", "SO-1001"]),
    ("invoice_no", True, ["SO-1001", "1002", "INV/23-24/0012"], ["pending", "", "x" * 41 + "1"]),
    ("sku", True, ["TSH-RED-42", "AB12", "40011"], ["red shirt", "RED-SHIRT"]),
]


@pytest.mark.parametrize(
    ("semantic", "gated", "yes", "no"), CASES, ids=[f"{c[0]}{'+header' * c[1]}" for c in CASES]
)
def test_value_detectors(semantic: str, gated: bool, yes: list[str], no: list[str]) -> None:
    d = detector(semantic, gated=gated)
    assert passes(d, yes) == [True] * len(yes)
    assert passes(d, no) == [False] * len(no)


def test_personal_data_inside_text() -> None:
    contains = sem.Detector("contains", Pii.PII, sem.CONTAINS)
    assert (
        passes(contains, ["call me at 9876543210 tomorrow", "mail ASHA@example.in", "+91 98765 43210"])
        == [True] * 3
    )
    assert passes(contains, ["order 12345", "ref 1234567890123", "no contact"]) == [False] * 3


def test_header_words_and_hints() -> None:
    assert sem.header_words("CustomerName", None) == ("customer", "name")
    assert sem.header_words("Mobile No.", "mobile_no") == ("mobile", "no", "mobile", "no")
    assert sem.header_words("A/C No") == ("a", "c", "no")

    def hint(header: str) -> str | None:
        found = sem.header_hint(sem.header_words(header))
        return found.semantic if found else None

    assert hint("Customer Name") == "person_name" and hint("NAME") == "person_name"
    assert hint("Father's Name") == "person_name" and hint("fullname") == "person_name"
    assert [hint(h) for h in ("Product Name", "Plan Name", "Branch Name", "Company", "Lineitem name")] == [
        None
    ] * 5
    assert hint("DOB") == "date_of_birth" and hint("Date of Birth") == "date_of_birth"
    assert hint("Address Line 1") == "address"
    assert hint("E-mail Address") is None and hint("IP Address") is None  # not postal addresses
    assert hint("Aadhaar No") == "sensitive_identifier" and hint("PAN") == "sensitive_identifier"
    assert hint("Japan Office") is None and hint("Company PAN") == "sensitive_identifier"  # whole words only
    assert hint("Bank A/C No") == "bank_account" and hint("Account Number") == "bank_account"
    assert hint("Medical Conditions") == "health"
    assert hint("Employee NI") == "sensitive_identifier" and hint("NI Number") == "sensitive_identifier"


def test_a_party_alone_is_personal() -> None:
    """ADR-0079: a text column named by a party holds its name, a person's as often as a business's."""

    def hint(header: str, kind: str = "text") -> str | None:
        found = sem.header_hint(sem.hint_words(header), kind)
        return found.semantic if found else None

    parties = (
        "Customer",
        "Client",
        "Party",
        "payee",
        "Supplier",
        "Deal owner",
        "Main contact",
        "Employee",
        "Bill To",
    )
    assert [hint(h) for h in parties] == ["party_name"] * len(parties)
    assert hint("partyledgername") == "party_name" and hint("RltdPties/Dbtr/Nm") == "person_name"
    assert hint("Kunde") == "party_name" and hint("ग्राहक") == "party_name"
    attributes = (
        "Customer ID",
        "Client Type",
        "Member Since",
        "Customer GSTIN",
        "Supplier Phone",
        "Party A/C",
    )
    assert [hint(h) for h in attributes] == [None] * len(attributes)
    assert hint("Customer Company") is None and hint("Associated Company") is None  # a business
    assert hint("Customer", "integer") is None  # the customers' numbers
    assert hint("Customer Name", "integer") == "person_name"  # a name hint names any type, as before


def test_names_in_other_spellings_and_scripts() -> None:
    assert sem.hint_words("名前 👤") == ("名前",)
    assert sem.hint_words("Prénom") == ("pr", "nom", "prénom")
    assert sem.hint_words("Customer Name") == sem.header_words("Customer Name")  # ASCII: as before

    def hint(header: str) -> str | None:
        found = sem.header_hint(sem.hint_words(header))
        return found.semantic if found else None

    names = ("名前 👤", "氏名", "नाम", "Cust Nm", "Naam", "Vorname", "Nombre", "Prénom", "이름")
    assert [hint(h) for h in names] == ["person_name"] * len(names)
    assert hint("Product Nm") is None and hint("Nom du produit") == "person_name"  # "produit" is not English
    assert hint("FN") == "person_name" and hint("الاسم") == "person_name"  # a vCard's name; Arabic "the name"
    assert (
        hint("Active (Y/N)") is None and hint("Assignee") == "party_name" and hint("Watchers") == "party_name"
    )


def test_notes_may_name_people_unless_a_few_fixed_values() -> None:
    """ADR-0079: "Credit limit 2 lakh; owner: Ramesh ji" is short, but it names a person."""
    short = {"avg_length": 18.0, "top_values": [{"value": "x", "count": 1}]}
    for header in ("Notes", "Memo", "Narration", "RmtInf/Ustrd", "Description", "टिप्पणी"):
        assert decide("text", header, stats=short, distinct=90) == (
            "free_text",
            "pii",
            "free text may name people",
        )
    fixed = {"top_values": [{"value": "Retainer", "count": 60}, {"value": "VAT 20%", "count": 40}]}
    assert decide("text", "Memo", stats=fixed, distinct=2) == ("enum", "none", "no personal data found")
    assert decide("text", "Note Type", stats=short, distinct=90)[:2] == (
        None,
        "none",
    )  # an attribute of notes
    assert decide("decimal", "Notes")[:2] == (None, "none")


def test_detectors_by_type_and_header() -> None:
    def names(kind: str, header: str) -> list[str]:
        return [
            d.semantic + ("+" if d.header else "") for d in sem.detectors_for(kind, sem.header_words(header))
        ]

    assert names("date", "Pincode") == []
    assert "pin_code+" not in names("integer", "Amount") and "pin_code+" in names("integer", "Pin Code")
    assert "bank_account+" in names("text", "Account No") and "sku+" in names("text", "Item Code")
    assert "invoice_no+" in names("text", "Order No") and "invoice_no+" not in names("integer", "Sort Order")


def decide(kind: str, header: str, shares: dict[str, float] | None = None, **kw: Any) -> tuple[Any, str, str]:
    stats = kw.pop("stats", {})
    out = sem.decide(
        kind,
        sem.hint_words(header),  # as the profiler reads a header
        stats,
        kw.pop("present", 100),
        kw.pop("distinct", 50),
        shares or {},
        kw.pop("contains", 0.0),
    )
    return (out.semantic or {}).get("type"), out.pii["class"], out.pii["because"]


def test_the_semantic_type_and_the_pii_class() -> None:
    assert decide("text", "Email", {"email": 0.95}) == ("email", "pii", "values: email")
    assert decide("text", "Info", {"email": 0.85}) == (
        None,
        "none",
        "no personal data found",
    )  # below 90 %
    assert decide("text", "Contact", {"email": 0.85}) == ("party_name", "pii", "header: party_name")
    assert decide("text", "Customer PAN", {"pan": 1.0})[:2] == ("pan", "sensitive_pii")
    assert decide("integer", "Mobile", {"phone": 1.0, "aadhaar": 0.0})[:2] == ("phone", "pii")
    # The header raises the class, never lowers it; a value type stays the semantic type.
    assert decide("text", "Customer Name", {"email": 1.0}) == ("email", "pii", "values: email")
    assert decide("text", "Customer Aadhaar", {"phone": 1.0}) == (
        "phone",
        "sensitive_pii",
        "header: sensitive_identifier",
    )
    assert decide("date", "DOB") == ("date_of_birth", "pii", "header: date_of_birth")
    assert decide("text", "Member Name") == ("person_name", "pii", "header: person_name")
    # Enumerations and free text from the profile itself.
    top = [{"value": "active", "count": 70}, {"value": "lapsed", "count": 30}]
    assert decide("text", "Status", stats={"top_values": top}, distinct=2) == (
        "enum",
        "none",
        "no personal data found",
    )
    long_text = {"avg_length": 64.0, "top_values": [{"value": "x", "count": 1}]}
    assert decide("text", "Notes", stats=long_text, distinct=90) == (
        "free_text",
        "pii",
        "free text may name people",
    )
    assert decide("text", "Comms", stats={"avg_length": 12.0}, contains=0.02)[1:] == (
        "pii",
        "values contain e-mail addresses or phone numbers",
    )
    assert decide("text", "Remarks", stats={"avg_length": 12.0}, contains=0.02)[:2] == (
        "free_text",
        "pii",
    )  # notes
    assert decide("decimal", "Amount") == (None, "none", "no personal data found")
