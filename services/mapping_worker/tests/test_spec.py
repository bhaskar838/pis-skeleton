"""The Mapping Spec document, its dry run through the real compiler, the τ_auto decision and the fallback to the rule
draft when the model's answer is not a valid spec."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from dcs_cbm.model import EntityDef
from dcs_contracts.mapping_spec import mapping_spec_errors
from mapping_worker.classify import classify
from mapping_worker.facts import Column, Dataset, ForeignKey, Link, Locale
from mapping_worker.proposal import FieldProposal, Proposal
from mapping_worker.rules import draft
from mapping_worker.spec import Decision, choose, decide, document
from mapping_worker.wide import unpivoted

TAU = 0.9


@pytest.fixture
def rules(members: Dataset, entities: dict[str, EntityDef], india: Locale) -> Proposal:
    proposal = draft(classify(members, entities), members, entities, india)
    assert proposal is not None
    return proposal


@pytest.fixture
def ctx(entities: dict[str, EntityDef], dictionary: dict[str, Any]) -> dict[str, Any]:
    return {
        "version": 3,
        "threshold": TAU,
        "tenant_id": "org_test",
        "entities": entities,
        "dictionary": dictionary,
    }


def test_a_sure_proposal_that_compiles_is_auto_accepted(
    rules: Proposal, members: Dataset, dictionary: dict[str, Any], ctx: dict[str, Any]
) -> None:
    decision = decide(rules, members, **ctx)
    assert decision is not None
    assert (decision.status, decision.confidence, decision.problems, decision.notes) == (
        "AUTO_ACCEPTED",
        1.0,
        (),
        (),
    )
    doc = decision.document
    assert not mapping_spec_errors(doc, dictionary)
    assert (doc["status"], doc["version"], doc["dataset_id"], doc["confidence"]) == (
        "AUTO_ACCEPTED",
        3,
        members.dataset_id,
        1.0,
    )
    assert doc["provenance"] == {"proposer": "rules:names@1"}
    assert doc["also_creates"] == ["membership"]
    assert doc["child_mappings"]["membership"]["fields"]["person_id"] == {
        "expr": "ref(person)",
        "confidence": 1.0,
    }


def test_a_doubtful_proposal_stays_a_draft(rules: Proposal, members: Dataset, ctx: dict[str, Any]) -> None:
    doubtful = dataclasses.replace(rules, key_confidence=0.8)
    decision = decide(doubtful, members, **ctx)
    assert decision is not None
    assert (decision.status, decision.confidence, decision.problems) == ("DRAFT", 0.8, ())
    assert decision.document["status"] == "DRAFT"


def test_a_proposal_that_does_not_compile_stays_a_draft(
    rules: Proposal, members: Dataset, ctx: dict[str, Any]
) -> None:
    person = {
        **rules.fields["person"],
        "date_of_birth": FieldProposal('parse_date(col("dob"), "%d/%m/%Y")', 1.0),
    }
    broken = dataclasses.replace(rules, fields={**rules.fields, "person": person})
    decision = decide(broken, members, **ctx)
    assert decision is not None
    assert decision.status == "DRAFT"
    assert any("dob" in problem for problem in decision.problems)


def test_a_required_field_left_out_fails_the_dry_run(
    make: Any, entities: dict[str, EntityDef], india: Locale, ctx: dict[str, Any]
) -> None:
    data = make(
        Column("Branch Code", "text", 0, 400),
        Column("City", "text"),
        Column("Opened On", "date", format="%Y-%m-%d"),
    )
    proposal = draft(classify(data, entities), data, entities, india)
    assert (
        proposal is not None and proposal.target == "location" and "name" not in proposal.fields["location"]
    )
    decision = decide(proposal, data, **ctx)
    assert decision is not None and decision.status == "DRAFT"
    assert any("name" in problem for problem in decision.problems)


def test_the_model_is_preferred_when_its_spec_is_valid(
    rules: Proposal, members: Dataset, ctx: dict[str, Any]
) -> None:
    model = dataclasses.replace(rules, proposer="llm:zai.glm-5:map_fields@v1")
    decision = choose(model, rules, members, **ctx)
    assert isinstance(decision, Decision)
    assert decision.document["provenance"]["proposer"] == "llm:zai.glm-5:map_fields@v1"
    alone = choose(None, rules, members, **ctx)  # llm_processing off: the rules alone
    assert alone is not None and (alone.status, alone.notes) == ("AUTO_ACCEPTED", ())


def test_an_invalid_model_spec_falls_back_to_the_rules(
    rules: Proposal, members: Dataset, ctx: dict[str, Any]
) -> None:
    model = dataclasses.replace(
        rules,
        proposer="llm:zai.glm-5:map_fields@v1",
        target="gym_member",  # not a CBM entity
        children=(),
        fields={"gym_member": rules.fields["person"]},
    )
    decision = choose(model, rules, members, **ctx)
    assert decision is not None
    assert decision.document["provenance"]["proposer"] == "rules:names@1"
    assert decision.status == "AUTO_ACCEPTED"
    assert decision.notes == (
        "the model's answer is not a valid Mapping Spec; the rule draft is used instead",
    )
    assert choose(model, None, members, **ctx) is None
    assert choose(None, None, members, **ctx) is None


def test_a_child_without_fields_is_not_a_valid_spec(
    rules: Proposal, members: Dataset, ctx: dict[str, Any]
) -> None:
    model = dataclasses.replace(rules, fields={"person": rules.fields["person"]})  # membership has no fields
    assert decide(model, members, **ctx) is None


def test_the_document_without_children(rules: Proposal) -> None:
    alone = dataclasses.replace(rules, children=(), fields={"person": rules.fields["person"]})
    doc = document(alone, dataset_id="0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c", version=1, status="DRAFT")
    assert "also_creates" not in doc and "child_mappings" not in doc
    assert not mapping_spec_errors(doc)


def test_row_filters_and_timestamps_reach_the_document(
    make: Any, entities: dict[str, EntityDef], dictionary: dict[str, Any], ctx: dict[str, Any], india: Locale
) -> None:
    """P2-T6b1: the rule draft's row filters go into the spec, and the compiler reads them with parse_datetime."""
    data = make(
        Column("Payment ID", "text", 0, 400),
        Column("Payment Date", "datetime", format="ISO 8601"),
        Column("Amount", "amount", format="decimal_point"),
        Column("Narration", "text", samples=("Sub Total", "UPI")),
        name="payments",
    )
    proposal = draft(classify(data, entities), data, entities, india)
    assert proposal is not None and proposal.row_filters
    decision = decide(proposal, data, **ctx)
    assert decision is not None and decision.problems == ()
    doc = decision.document
    assert doc["row_filters"] == [{"exclude": f} for f in proposal.row_filters]
    assert doc["fields"]["paid_at"]["expr"].startswith('parse_datetime(col("Payment Date")')
    assert not mapping_spec_errors(doc, dictionary)


def test_no_row_filters_no_key(rules: Proposal) -> None:
    doc = document(rules, dataset_id="0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c", version=1, status="DRAFT")
    assert "row_filters" not in doc


def branch_sales(make: Any) -> Dataset:
    """Sales per branch, a column per month (P2-T6b2)."""
    return make(
        Column("Branch Code", "text", 0, 12),
        Column("Branch", "text", 0, 12),
        *(Column(m, "amount", 0, 12, format="decimal_point") for m in ("Apr-24", "May-24", "Jun-24")),
        name="sales by branch",
        rows=12,
    )


def test_an_unpivot_makes_a_v2_document(
    make: Any, entities: dict[str, EntityDef], dictionary: dict[str, Any], ctx: dict[str, Any], india: Locale
) -> None:
    """P2-T6b2: Mapping Spec v2 (ADR-0065), compiled against the sheet's own columns; a person checks it."""
    long = unpivoted(branch_sales(make))
    assert long is not None
    proposal = draft(classify(long, entities), long, entities, india)
    assert proposal is not None
    decision = decide(proposal, long, **ctx)
    assert decision is not None and decision.problems == ()
    assert decision.status == "DRAFT"  # an unpivot stays below the default threshold
    doc = decision.document
    assert doc["mapping_spec_version"] == "2.0"
    assert doc["unpivot"] == {"columns": ["Apr-24", "May-24", "Jun-24"], "name": "Date", "value": "Amount"}
    assert not mapping_spec_errors(doc, dictionary)
    assert document(dataclasses.replace(proposal, unpivot=None), dataset_id=long.dataset_id, version=1,
                    status="DRAFT")["mapping_spec_version"] == "1.0"  # fmt: skip


@pytest.mark.parametrize("whose", ["the model's", "the rules'"])
def test_a_link_makes_a_v3_document_whoever_wins(
    whose: str, make: Any, ctx: dict[str, Any], entities: dict[str, EntityDef], dictionary: dict[str, Any]
) -> None:
    """ADR-0193: ``ref_of`` is Mapping Spec v3's. The source's foreign key is written into the proposal that is
    chosen, though neither the model nor the rules wrote it."""
    data = dataclasses.replace(
        make(Column("order_id", "integer", 0, 150), Column("qty", "integer", 0, 9), name="order_items"),
        foreign=(ForeignKey(("order_id",), "orders", ("id",)),),
        links=(Link("orders", ("order_id",), ("order",), 'trim(col("order_id"))'),),
    )
    given = Proposal(
        "llm:zai.glm-5:map_fields@v4",
        "order_line",
        (),
        'concat(trim(col("order_id")), "|", trim(col("qty")))',
        1.0,
        0.95,
        {"order_line": {"quantity": FieldProposal('cast(col("qty"), int)', 0.95)}},
    )
    decision = (
        choose(given, None, data, **ctx) if whose == "the model's" else choose(None, given, data, **ctx)
    )
    assert decision is not None and (decision.status, decision.problems) == ("AUTO_ACCEPTED", ())
    assert decision.document["mapping_spec_version"] == "3.0"
    assert not mapping_spec_errors(decision.document, dictionary)
    assert decision.document["fields"]["order_id"] == {
        "expr": 'ref_of(order, "orders", trim(col("order_id")))',
        "confidence": 1.0,
    }
