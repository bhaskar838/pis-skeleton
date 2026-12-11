"""The DRP's rules that need no database (ADR-0070): which field gives an entity's history, months and gaps,
domain readiness, the content hash, and that a document of this shape passes its contract."""

from __future__ import annotations

import copy
from datetime import date
from typing import Any

import pytest

from dcs_cbm.entities import CBM
from dcs_cbm.model import Domain
from dcs_contracts.drp import drp_errors
from dcs_transform.drp import content_hash, history_field, months_between, needed_columns, readiness


def test_the_history_field_is_the_first_required_date_else_the_first_needed() -> None:
    # Pinned: tools' history requirements read these (a change is a change of what the DRP says)
    chosen = {e.table: history_field(e) for e in CBM.entities}
    assert {t: chosen[t] for t in ("invoice", "payment", "order", "membership", "party", "employee")} == {
        "invoice": "issued_on",
        "payment": "paid_at",
        "order": "ordered_at",
        "membership": "start_date",
        "party": "first_seen_at",
        "employee": "hired_on",
    }
    assert chosen["order_line"] is None and chosen["person"] is None
    # Every fact with a dated field has a history
    for e in CBM.entities:
        dated = any(
            f.spec.type.value in ("date", "timestamp") and (f.spec.required or f.spec.needed)
            for f in e.fields
        )
        assert (chosen[e.table] is not None) == dated, e.table


def test_needed_fields_and_their_columns() -> None:
    assert needed_columns(CBM.entity("person")) == {
        "full_name": "full_name",
        "email": "email",
        "phone_e164": "phone_e164",
    }
    for e in CBM.entities:
        assert set(needed_columns(e)) == {f.name for f in e.fields if f.spec.needed}
        assert all(c in {col.name for col in e.columns} for c in needed_columns(e).values()), e.table


@pytest.mark.parametrize(
    ("first", "last", "months"),
    [
        (date(2026, 1, 31), date(2026, 1, 1), 1),
        (date(2026, 1, 1), date(2026, 3, 31), 3),
        (date(2024, 8, 1), date(2026, 11, 4), 28),
    ],
)
def test_months_count_both_ends(first: date, last: date, months: int) -> None:
    assert months_between(min(first, last), max(first, last)) == months


def absent() -> dict[str, Any]:
    return {e.table: {"present": False} for e in CBM.entities}


def present(completeness: dict[str, float]) -> dict[str, Any]:
    return {"present": True, "rows": 10, "completeness": completeness}


def test_domains_are_missing_partial_or_ready() -> None:
    entities = absent()
    assert set(readiness(CBM, entities).values()) == {"MISSING"}
    assert set(readiness(CBM, entities)) == {d.value for d in Domain}
    entities["ledger_account"] = present({})  # a finance dimension but no finance fact
    entities["person"] = present({"full_name": 1.0, "email": 0.7, "phone_e164": 0.8})  # party has no facts
    got = readiness(CBM, entities)
    assert (got["finance"], got["party"]) == ("PARTIAL", "READY")
    entities["invoice"] = present({"issued_on": 1.0, "total_minor": 1.0, "due_on": 0.2})
    assert readiness(CBM, entities)["finance"] == "PARTIAL"  # 0.73 on average: below 0.8
    entities["invoice"] = present({"issued_on": 1.0, "total_minor": 1.0, "due_on": 0.5})
    assert readiness(CBM, entities)["finance"] == "READY"
    entities["person"] = present({"full_name": 0.5, "email": 0.5})
    assert readiness(CBM, entities)["party"] == "PARTIAL"


def document() -> dict[str, Any]:
    entities: dict[str, Any] = absent()
    entities["invoice"] = {
        "present": True,
        "rows": 3,
        "parties": 2,
        "history": {
            "field": "issued_on",
            "first": "2026-09-05",
            "last": "2026-11-07",
            "months": 3,
            "gap_months": 1,
        },
        "completeness": {"issued_on": 1.0, "party_id": 0.6667},
        "base_amounts": 0.6667,
        "dq_score": None,
        "freshness_hours": 5.0,
        "sources": ["src_files"],
    }
    return {
        "drp_version": "1.0",
        "tenant_id": "t_a1b2c3d4e5",
        "generated_at": "2026-11-08T15:00:00Z",
        "tps_version": "1.2.0",
        "cbm_version": "0.11",
        "business_signals": {
            "revenue_model": ["transactional"],
            "b2c_ratio": None,
            "locations": 0,
            "currencies": ["INR", "USD"],
            "channels": [],
        },
        "entities": entities,
        "domains": readiness(CBM, entities),
    }


def test_a_document_of_this_shape_passes_its_contract() -> None:
    doc = document()
    assert drp_errors(doc) == []
    broken = copy.deepcopy(doc)
    broken["entities"]["invoice"]["rows"] = 0
    broken["entities"]["bill"] = {"present": False, "rows": 0}
    broken["domains"]["finance"] = "GREEN"
    assert drp_errors(broken) == [
        "/domains/finance: enum",
        "/entities/bill: oneOf",
        "/entities/invoice: oneOf",
    ]


def test_the_content_hash_leaves_out_the_clock() -> None:
    doc = document()
    later = copy.deepcopy(doc)
    later["generated_at"] = "2026-11-09T15:00:00Z"
    later["entities"]["invoice"]["freshness_hours"] = 29.0
    assert content_hash(later) == content_hash(doc)
    later["entities"]["invoice"]["rows"] = 4
    assert content_hash(later) != content_hash(doc)
