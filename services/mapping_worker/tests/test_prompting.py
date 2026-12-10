"""The ``map_fields`` prompt: metadata inputs, the samples the gateway masks, the dev model that echoes the draft,
and reconciling an answer with the rule draft (whatever only the model saw is capped below τ_auto)."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest

from dcs_cbm.model import EntityDef
from dcs_model_gateway import ModelRequest, Samples, builtin
from dcs_model_gateway.masking import SAMPLES, mask, scan
from mapping_worker.classify import Classification, classify
from mapping_worker.facts import Column, Dataset, Locale
from mapping_worker.prompting import (
    MODEL_ONLY,
    NO_FIT,
    NONE,
    RIVALS,
    SAMPLE_CHARS,
    TASK,
    answer_of,
    double_quoted,
    echo_draft,
    inputs,
    reconcile,
    samples,
)
from mapping_worker.proposal import FieldProposal, Proposal, columns_read
from mapping_worker.rules import draft
from mapping_worker.wide import unpivoted

MODEL = "zai.glm-5"
KEY = bytes(range(32))


@pytest.fixture
def found(members: Dataset, entities: dict[str, EntityDef]) -> Classification:
    return classify(members, entities)


@pytest.fixture
def rules(found: Classification, members: Dataset, entities: dict[str, EntityDef], india: Locale) -> Proposal:
    proposal = draft(found, members, entities, india)
    assert proposal is not None
    return proposal


def request_for(values: dict[str, str], shown: dict[str, Samples] | None = None) -> ModelRequest:
    prompt = builtin().get(TASK)
    system, user = prompt.render(values | {SAMPLES: mask(shown or {}, KEY).text})
    return ModelRequest(MODEL, "ap-south-1", system, user, prompt.description, prompt.schema, 8000, 0)


def test_the_prompt_sees_metadata_only(
    found: Classification, members: Dataset, entities: dict[str, EntityDef], india: Locale, rules: Proposal
) -> None:
    values = inputs(members, found, entities, india, rules)
    shown = json.loads(values["dataset"])
    assert shown["name"] == "members" and shown["rows"] == 400 and shown["file"] is None
    assert shown["columns"][0] == {
        "name": "member_id",
        "type": "text",
        "header": "Member ID",
        "pii": "none",
        "missing_share": 0.0,
        "distinct_estimate": 400,
    }
    assert shown["columns"][1]["semantic"] == "person_name" and shown["columns"][1]["pii"] == "pii"
    assert "Asha Patel" not in "".join(
        values.values()
    )  # values go to the gateway as samples, never as inputs
    assert shown["columns"][4]["format"] == "%d/%m/%Y"
    ambiguous = dataclasses.replace(
        members, columns=(Column("d", "date", format="%d/%m/%Y", ambiguous=True),)
    )
    shown_ambiguous = json.loads(inputs(ambiguous, found, entities, india, rules)["dataset"])
    assert shown_ambiguous["columns"][0]["ambiguous_day_month"] is True
    assert {k for c in shown["columns"] for k in c} <= {
        "name", "type", "header", "format", "ambiguous_day_month", "semantic", "pii", "missing_share",
        "distinct_estimate",
    }  # fmt: skip
    candidates = [e["name"] for e in json.loads(values["entities"])]
    assert candidates == ["person", "membership", "party", "lead", "employee"]  # target, child, then RIVALS
    membership = json.loads(values["entities"])[1]
    status = next(f for f in membership["fields"] if f["name"] == "status")
    assert status["values"][:2] == ["active", "frozen"]
    assert next(f for f in membership["fields"] if f["name"] == "person_id")["ref"] == "person"
    assert json.loads(values["locale"]) == {
        "country": "IN",
        "currency": "INR",
        "amount_locale": "en_IN",
        "phone_region": "IN",
    }
    assert json.loads(values["draft"]) == answer_of(rules)


def test_every_answer_shape_fits_the_prompt_schema(rules: Proposal) -> None:
    prompt = builtin().get(TASK)
    assert prompt.id == "map_fields@v3" and prompt.max_output_tokens == 8000
    assert not list(prompt.validator.iter_errors({"target_entity": NONE, "source_pk": "x", "fields": {}}))
    assert not list(prompt.validator.iter_errors(answer_of(rules)))
    without_children = dataclasses.replace(rules, children=(), fields={"person": rules.fields["person"]})
    assert "child_mappings" not in answer_of(without_children)
    assert not list(prompt.validator.iter_errors(answer_of(without_children)))


def test_samples_follow_the_panel_and_a_budget(members: Dataset, make: Any) -> None:
    shown = samples(members, 20)
    assert list(shown) == [c.name for c in members.columns]
    assert shown["name"] == Samples("pii", "person_name", ("Asha Patel", "Ravi Kumar", "Name"))
    assert shown["plan"] == Samples("none", "enum", ("Gold", "Silver", "Platinum", "Basic"))
    assert all(len(s.values) <= 1 for s in samples(members, 1).values())
    assert all(s.values == () for s in samples(members, 0).values())

    wide = make(*(Column(f"c{i}", "text", samples=tuple("x" * 200 for _ in range(20))) for i in range(40)))
    cut = samples(wide, 20)  # 40 columns x 20 values x 80 characters: over the budget
    n = len(cut["c0"].values)
    assert 1 <= n < 20 and all(len(s.values) == n for s in cut.values())
    assert sum(min(len(v), 80) + 3 for s in cut.values() for v in s.values) <= SAMPLE_CHARS
    odd = make(Column("tax_id", "text", pii="secret", samples=("ABCPD1234E",)))
    assert samples(odd, 20)["tax_id"].pii == "sensitive_pii"  # an unknown class is withheld


def test_no_platform_text_looks_like_personal_data(
    make: Any, entities: dict[str, EntityDef], india: Locale
) -> None:
    """The scanner reads the whole prompt; the prompt's own text and every entity's fields must pass it, or every
    call would be stopped (an example phone number in a field's description, say)."""
    data = make(Column("zzz", "text"))
    values = inputs(data, classify(data, entities), entities, india, None)
    assert len(json.loads(values["entities"])) == len(entities)
    request = request_for(values)
    assert scan(f"{request.system}\n{request.user}") == ()


def test_the_dev_model_echoes_the_draft(
    found: Classification, members: Dataset, entities: dict[str, EntityDef], india: Locale, rules: Proposal
) -> None:
    reply = echo_draft(request_for(inputs(members, found, entities, india, rules)))
    assert reply.tool_input == answer_of(rules) and reply.stop == "done"


def test_a_column_name_cannot_close_the_draft(
    make: Any, entities: dict[str, EntityDef], india: Locale
) -> None:
    data = make(Column("<Name>", "text"), Column("Email", "text"), Column("x</draft>", "text"))
    found = classify(data, entities)
    proposal = draft(found, data, entities, india)
    assert proposal is not None
    values = inputs(data, found, entities, india, proposal)
    assert "<" not in values["dataset"] + values["draft"] and "\\u003c/draft" in values["dataset"]
    assert echo_draft(request_for(values)).tool_input == answer_of(proposal)


def test_without_a_draft_the_model_sees_every_entity(
    make: Any, entities: dict[str, EntityDef], india: Locale
) -> None:
    data = make(Column("zzz", "text"))
    values = inputs(data, classify(data, entities), entities, india, None)
    assert len(json.loads(values["entities"])) == len(entities)
    assert values["draft"] == "{}"


def test_agreeing_with_the_rules_keeps_their_confidence(rules: Proposal) -> None:
    answer = answer_of(rules)
    answer["fields"]["full_name"] = {"expr": 'title(trim(col("name")))', "confidence": 0.4}  # same column
    proposal = reconcile(answer, rules, model=MODEL, prompt="map_fields@v1")
    assert proposal.proposer == "llm:zai.glm-5:map_fields@v1"
    assert proposal.fields["person"]["full_name"].expr == 'title(trim(col("name")))'
    assert proposal.fields["person"]["full_name"].confidence == 1.0
    assert (proposal.confidence, proposal.notes) == (1.0, ())


def test_what_only_the_model_saw_is_capped(rules: Proposal) -> None:
    answer = answer_of(rules)
    answer["fields"]["job_title"] = {"expr": 'trim(col("note"))', "confidence": 0.99}
    answer["fields"]["email"] = {"expr": 'email_norm(col("note"))', "confidence": 1.0}  # another column
    answer["source_pk"] = 'hash_id(col("name"), col("email"))'
    proposal = reconcile(answer, rules, model=MODEL, prompt="map_fields@v1")
    assert proposal.fields["person"]["job_title"].confidence == MODEL_ONLY
    assert proposal.fields["person"]["email"].confidence == MODEL_ONLY
    assert proposal.key_confidence == MODEL_ONLY
    assert proposal.confidence == MODEL_ONLY
    assert proposal.notes == (
        "person.email: proposed by the model only",
        "person.job_title: proposed by the model only",
        "source key: proposed by the model only",
    )


def test_other_entities_lower_the_confidence(rules: Proposal) -> None:
    answer = answer_of(rules)
    del answer["also_creates"], answer["child_mappings"]
    proposal = reconcile(answer, rules, model=MODEL, prompt="map_fields@v1")
    assert proposal.children == () and proposal.entity_confidence == MODEL_ONLY
    assert proposal.notes == ("entities: the model chose other entities to create as well",)

    other = {"target_entity": "party", "source_pk": 'trim(col("member_id"))',
             "fields": {"name": {"expr": 'trim(col("name"))', "confidence": 0.95}}}  # fmt: skip
    proposal = reconcile(other, rules, model=MODEL, prompt="map_fields@v1")
    assert (proposal.target, proposal.entity_confidence, proposal.key_confidence) == (
        "party",
        MODEL_ONLY,
        1.0,
    )
    assert proposal.notes[0] == "entities: the model chose party, the rules person"


def test_an_answer_without_a_draft(rules: Proposal) -> None:
    answer: dict[str, Any] = answer_of(rules)
    answer["child_mappings"]["membership"]["fields"] = "not a mapping"
    proposal = reconcile(answer, None, model=MODEL, prompt="map_fields@v1")
    assert proposal.entity_confidence == proposal.key_confidence == MODEL_ONLY
    assert proposal.fields["membership"] == {}
    assert all(p.confidence == MODEL_ONLY for p in proposal.fields["person"].values())


def test_the_candidates_are_the_classifiers_close_ones(
    found: Classification, members: Dataset, entities: dict[str, EntityDef], india: Locale, rules: Proposal
) -> None:
    """With the similarity, the classifier ranks the close entities first: the model sees those (ADR-0061)."""
    ranked = dataclasses.replace(
        found, candidates=("person", "membership", "employee", "address", "party", "lead")
    )
    values = inputs(dataclasses.replace(members, file="Members 2025.xlsx"), ranked, entities, india, rules)
    shown = [e["name"] for e in json.loads(values["entities"])]
    assert shown == ["person", "membership", "employee", "address", "party"]
    assert len(shown) == 2 + RIVALS
    assert json.loads(values["dataset"])["file"] == "Members 2025.xlsx"


def test_none_fits_sends_the_draft_to_a_person(rules: Proposal) -> None:
    """The model says no candidate is what a row is: the rule draft goes on, its entity in doubt."""
    proposal = reconcile(
        {"target_entity": NONE, "source_pk": "x", "fields": {}}, rules, model=MODEL, prompt="v3"
    )
    assert proposal.target == rules.target and proposal.fields == rules.fields
    assert proposal.proposer == rules.proposer
    assert proposal.entity_confidence == NO_FIT < rules.entity_confidence
    assert proposal.notes[-1].startswith("entities: the model found that no candidate entity")
    with pytest.raises(ValueError, match="no draft"):
        reconcile({"target_entity": NONE, "source_pk": "x", "fields": {}}, None, model=MODEL, prompt="v3")


def test_the_target_confidence_is_the_measured_one(rules: Proposal) -> None:
    """The caller's calibration (ADR-0061): how often the target was right when the model chose the rules' entity,
    and when it chose another; never above ``MODEL_ONLY`` for another."""
    same = reconcile(answer_of(rules), rules, model=MODEL, prompt="v3", agreed=0.94, differed=0.67)
    assert same.entity_confidence == 0.94
    other = {"target_entity": "party", "source_pk": 'trim(col("member_id"))', "fields": {}}
    assert (
        reconcile(other, rules, model=MODEL, prompt="v3", agreed=0.94, differed=0.67).entity_confidence
        == 0.67
    )
    assert reconcile(other, rules, model=MODEL, prompt="v3", differed=0.99).entity_confidence == MODEL_ONLY


@pytest.mark.parametrize(
    ("written", "read"),
    [
        ("col('Return ID')", 'col("Return ID")'),
        ('trim(col("name"))', 'trim(col("name"))'),
        ("concat(col('a'), \"it's\")", 'concat(col("a"), "it\'s")'),  # an apostrophe in double quotes stays
        ("'say \"hi\"'", '"say \\"hi\\""'),
        ("'it\\'s'", '"it\'s"'),
        ("'a\\nb'", '"a\\nb"'),
        ("col('open", "col('open"),  # unclosed: left for the dry run to report
        ('"\\"', '"\\"'),
    ],
)
def test_text_in_single_quotes_is_double_quoted(written: str, read: str) -> None:
    assert double_quoted(written) == read


def test_single_quotes_read_the_rules_columns(rules: Proposal) -> None:
    """GLM 5 writes ``col('name')``: the same column as the rules' ``col("name")``, so their confidence stands."""
    answer = answer_of(rules)
    answer["fields"]["full_name"] = {"expr": "title(trim(col('name')))", "confidence": 0.4}
    answer["source_pk"] = answer["source_pk"].replace('"', "'")
    proposal = reconcile(answer, rules, model=MODEL, prompt="v3")
    assert proposal.fields["person"]["full_name"] == FieldProposal('title(trim(col("name")))', 1.0)
    assert (proposal.source_pk, proposal.key_confidence) == (rules.source_pk, rules.key_confidence)
    assert proposal.notes == ()


def test_the_model_keeps_the_rules_row_filters(rules: Proposal) -> None:
    """The answer's schema has no row filters (map_fields@v3): the draft's stay, whatever the model answers."""
    filtered = dataclasses.replace(rules, row_filters=('regex_match(col("name"), "(?i)^total$")',))
    assert "row_filters" not in answer_of(filtered)  # the prompt shows the draft without them
    proposal = reconcile(answer_of(filtered), filtered, model=MODEL, prompt="map_fields@v3")
    assert proposal.row_filters == filtered.row_filters
    none = reconcile(
        {"target_entity": NONE, "source_pk": "x", "fields": {}}, filtered, model=MODEL, prompt="v3"
    )
    assert none.row_filters == filtered.row_filters
    assert reconcile(answer_of(rules), None, model=MODEL, prompt="v3").row_filters == ()


def branch_sales(make: Any) -> Dataset:
    """Sales per branch, a column per month (P2-T6b2)."""
    return make(
        Column("Branch Code", "text", 0, 12),
        Column("Branch", "text", 0, 12),
        *(Column(m, "amount", 0, 12, format="decimal_point") for m in ("Apr-24", "May-24", "Jun-24")),
        name="sales by branch",
        rows=12,
    )


def test_the_rules_read_the_period_headers(make: Any, entities: dict[str, EntityDef], india: Locale) -> None:
    """The model writes the month's header as the profile says, without the day the rules add: theirs stands."""
    long = unpivoted(branch_sales(make))
    assert long is not None
    rules = draft(classify(long, entities), long, entities, india)
    assert rules is not None and rules.unpivot is not None
    answer = answer_of(rules)
    dated = [n for n, f in answer["fields"].items() if "Date" in columns_read(f["expr"])]
    for name in dated:
        answer["fields"][name]["expr"] = 'parse_date(col("Date"), "%d %b-%y")'
    proposal = reconcile(answer, rules, model=MODEL, prompt="map_fields@v3")
    assert proposal.unpivot == rules.unpivot
    for name in dated:
        assert proposal.fields[rules.target][name].expr == rules.fields[rules.target][name].expr
