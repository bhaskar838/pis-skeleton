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
from mapping_worker.facts import Column, Dataset, Link, Locale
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
    quoted_columns,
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


@pytest.fixture
def seen(members: Dataset, entities: dict[str, EntityDef], india: Locale) -> dict[str, Any]:
    """What ``reconcile`` checks the answer's expressions against: the dataset, the CBM and the organisation."""
    return {"dataset": members, "entities": entities, "locale": india}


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
    assert prompt.id == "map_fields@v4" and prompt.max_output_tokens == 8000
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


def test_agreeing_with_the_rules_keeps_their_confidence(rules: Proposal, seen: dict[str, Any]) -> None:
    answer = answer_of(rules)
    answer["fields"]["code"] = {"expr": 'upper(trim(col("member_id")))', "confidence": 0.4}  # same column
    proposal = reconcile(answer, rules, model=MODEL, prompt="map_fields@v1", **seen)
    assert proposal.proposer == "llm:zai.glm-5:map_fields@v1"
    assert proposal.fields["person"]["code"].expr == 'upper(trim(col("member_id")))'
    assert proposal.fields["person"]["code"].confidence == rules.fields["person"]["code"].confidence
    assert (proposal.confidence, proposal.notes) == (1.0, ())


def test_what_only_the_model_saw_is_capped(rules: Proposal, seen: dict[str, Any]) -> None:
    answer = answer_of(rules)
    answer["fields"]["job_title"] = {"expr": 'trim(col("note"))', "confidence": 0.99}
    answer["fields"]["email"] = {"expr": 'email_norm(col("note"))', "confidence": 1.0}  # another column
    answer["source_pk"] = 'hash_id(col("name"), col("email"))'
    proposal = reconcile(answer, rules, model=MODEL, prompt="map_fields@v1", **seen)
    assert proposal.fields["person"]["job_title"].confidence == MODEL_ONLY
    assert proposal.fields["person"]["email"].confidence == MODEL_ONLY
    assert proposal.key_confidence == MODEL_ONLY
    assert proposal.confidence == MODEL_ONLY
    assert proposal.notes == (
        "person.email: proposed by the model only",
        "person.job_title: proposed by the model only",
        "source key: proposed by the model only",
    )


def test_other_entities_lower_the_confidence(rules: Proposal, seen: dict[str, Any]) -> None:
    answer = answer_of(rules)
    del answer["also_creates"], answer["child_mappings"]
    proposal = reconcile(answer, rules, model=MODEL, prompt="map_fields@v1", **seen)
    assert proposal.entity_confidence == MODEL_ONLY
    assert proposal.notes[0] == "entities: the model chose other entities to create as well"
    # the membership the model left out reads columns nothing else reads: the rules' is kept (P2-T14)
    assert (
        proposal.children == ("membership",) and proposal.fields["membership"] == rules.fields["membership"]
    )

    other = {"target_entity": "party", "source_pk": 'trim(col("member_id"))',
             "fields": {"name": {"expr": 'trim(col("name"))', "confidence": 0.95}}}  # fmt: skip
    proposal = reconcile(other, rules, model=MODEL, prompt="map_fields@v1", **seen)
    assert (proposal.target, proposal.entity_confidence, proposal.key_confidence) == (
        "party",
        MODEL_ONLY,
        1.0,
    )
    assert proposal.notes[0] == "entities: the model chose party, the rules person"


def test_an_answer_without_a_draft(rules: Proposal, seen: dict[str, Any]) -> None:
    answer: dict[str, Any] = answer_of(rules)
    answer["child_mappings"]["membership"]["fields"] = "not a mapping"
    proposal = reconcile(answer, None, model=MODEL, prompt="map_fields@v1", **seen)
    assert proposal.entity_confidence == proposal.key_confidence == MODEL_ONLY
    # nothing to create a membership from
    assert "membership" not in proposal.children and "membership" not in proposal.fields
    assert "membership: no field of it is left, so this mapping does not create it" in proposal.notes
    assert all(p.confidence == MODEL_ONLY for p in proposal.fields["person"].values())


def test_a_personal_column_is_read_as_the_rules_read_it(rules: Proposal, seen: dict[str, Any]) -> None:
    """The model saw a personal column's values as tokens, the rules its profile: where both read that column, the
    rules' expression is kept (a date of birth shown as 9999-99-99 is not ISO). Elsewhere the model's stays."""
    answer = answer_of(rules)
    answer["fields"]["email"] = {"expr": 'lower(trim(col("email")))', "confidence": 1}
    answer["child_mappings"]["membership"]["fields"]["plan_name"] = {
        "expr": 'upper(col("plan"))',
        "confidence": 1,
    }
    proposal = reconcile(answer, rules, model=MODEL, prompt="map_fields@v4", **seen)
    assert proposal.fields["person"]["email"].expr == 'email_norm(col("email"))'
    assert proposal.fields["membership"]["plan_name"].expr == 'upper(col("plan"))'


def test_a_field_the_entity_does_not_have_is_left_out(rules: Proposal, seen: dict[str, Any]) -> None:
    """A misnamed field (``phone`` for ``phone_e164``) is dropped alone: the rest of the answer stays, and the
    version waits for a person (ADR-0080)."""
    answer = answer_of(rules)
    answer["fields"]["phone"] = {"expr": 'col("member_id")', "confidence": 1}
    proposal = reconcile(answer, rules, model=MODEL, prompt="map_fields@v4", **seen)
    assert proposal.fields["person"].keys() == rules.fields["person"].keys()
    assert proposal.children == rules.children
    assert "person.phone: person has no such field, so the model's expression does not fit" in proposal.notes
    assert proposal.entity_confidence <= MODEL_ONLY


def test_a_child_left_without_a_field_goes_with_its_references(rules: Proposal, seen: dict[str, Any]) -> None:
    """A child whose only field is misnamed cannot be created: it is dropped, with every reference to it, instead
    of the whole answer failing the spec's check."""
    answer = answer_of(rules)
    answer["also_creates"] = [*answer["also_creates"], "party"]
    answer["child_mappings"]["party"] = {
        "fields": {"display_name": {"expr": 'col("member_id")', "confidence": 1}}
    }
    answer["fields"]["party_id"] = {"expr": "ref(party)", "confidence": 1}
    proposal = reconcile(answer, rules, model=MODEL, prompt="map_fields@v4", **seen)
    assert "party" not in proposal.children and "party" not in proposal.fields
    assert "party_id" not in proposal.fields["person"]
    assert {
        "party.display_name: party has no such field, so the model's expression does not fit",
        "party: no field of it is left, so this mapping does not create it",
        "person.party_id: it refers to a record this mapping does not create, and is left out",
    } <= set(proposal.notes)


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


def test_none_fits_sends_the_draft_to_a_person(rules: Proposal, seen: dict[str, Any]) -> None:
    """The model says no candidate is what a row is: the rule draft goes on, its entity in doubt."""
    proposal = reconcile(
        {"target_entity": NONE, "source_pk": "x", "fields": {}}, rules, model=MODEL, prompt="v3", **seen
    )
    assert proposal.target == rules.target and proposal.fields == rules.fields
    assert proposal.proposer == rules.proposer
    assert proposal.entity_confidence == NO_FIT < rules.entity_confidence
    assert proposal.notes[-1].startswith("entities: the model found that no candidate entity")
    with pytest.raises(ValueError, match="no draft"):
        reconcile(
            {"target_entity": NONE, "source_pk": "x", "fields": {}}, None, model=MODEL, prompt="v3", **seen
        )


def test_the_target_confidence_is_the_measured_one(rules: Proposal, seen: dict[str, Any]) -> None:
    """The caller's calibration (ADR-0061): how often the target was right when the model chose the rules' entity,
    and when it chose another; never above ``MODEL_ONLY`` for another."""
    same = reconcile(answer_of(rules), rules, model=MODEL, prompt="v3", agreed=0.94, differed=0.67, **seen)
    assert same.entity_confidence == 0.94
    other = {"target_entity": "party", "source_pk": 'trim(col("member_id"))', "fields": {}}
    assert (
        reconcile(
            other, rules, model=MODEL, prompt="v3", agreed=0.94, differed=0.67, **seen
        ).entity_confidence
        == 0.67
    )
    assert (
        reconcile(other, rules, model=MODEL, prompt="v3", differed=0.99, **seen).entity_confidence
        == MODEL_ONLY
    )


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


def test_single_quotes_read_the_rules_columns(rules: Proposal, seen: dict[str, Any]) -> None:
    """GLM 5 writes ``col('member_id')``: the same column as the rules' ``col("member_id")``, so their confidence
    stands."""
    answer = answer_of(rules)
    answer["fields"]["code"] = {"expr": "upper(trim(col('member_id')))", "confidence": 0.4}
    answer["source_pk"] = answer["source_pk"].replace('"', "'")
    proposal = reconcile(answer, rules, model=MODEL, prompt="v3", **seen)
    assert proposal.fields["person"]["code"] == FieldProposal(
        'upper(trim(col("member_id")))', rules.fields["person"]["code"].confidence
    )
    assert (proposal.source_pk, proposal.key_confidence) == (rules.source_pk, rules.key_confidence)
    assert proposal.notes == ()


def test_the_model_keeps_the_rules_row_filters(rules: Proposal, seen: dict[str, Any]) -> None:
    """The answer's schema has no row filters (map_fields@v3): the draft's stay, whatever the model answers."""
    filtered = dataclasses.replace(rules, row_filters=('regex_match(col("name"), "(?i)^total$")',))
    assert "row_filters" not in answer_of(filtered)  # the prompt shows the draft without them
    proposal = reconcile(answer_of(filtered), filtered, model=MODEL, prompt="map_fields@v3", **seen)
    assert proposal.row_filters == filtered.row_filters
    none = reconcile(
        {"target_entity": NONE, "source_pk": "x", "fields": {}}, filtered, model=MODEL, prompt="v3", **seen
    )
    assert none.row_filters == filtered.row_filters
    assert reconcile(answer_of(rules), None, model=MODEL, prompt="v3", **seen).row_filters == ()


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
    proposal = reconcile(
        answer, rules, model=MODEL, prompt="map_fields@v3", dataset=long, entities=entities, locale=india
    )
    assert proposal.unpivot == rules.unpivot
    for name in dated:
        assert proposal.fields[rules.target][name].expr == rules.fields[rules.target][name].expr


@pytest.mark.parametrize(
    ("written", "read"),
    [
        ("trim(col(name))", 'trim(col("name"))'),
        ("concat(col(member_id), col(plan))", 'concat(col("member_id"), col("plan"))'),
        (
            "to_minor(col(Fee (USD)), USD)",
            'to_minor(col("Fee (USD)"), USD)',
        ),  # USD stays: the check refuses it
        ('concat("col(name)", col(name))', 'concat("col(name)", col("name"))'),  # text in quotes stays
        ('col("name")', 'col("name")'),
        ("col(nobody)", "col(nobody)"),  # not a column of the dataset
        ("xcol(name)", "xcol(name)"),
        ("col(name", "col(name"),
    ],
)
def test_a_column_name_without_quotes_gets_them(written: str, read: str) -> None:
    """GLM 5 drops every quote in some answers (``col(Date)``): a dataset column's quotes are put back (P2-T14)."""
    assert quoted_columns(written, ("member_id", "name", "plan", "Fee (USD)", "")) == read


def test_what_does_not_fit_is_mended(rules: Proposal, seen: dict[str, Any]) -> None:
    """A model expression that does not fit its field: the rules' field for the column the model named, else the
    model's column written as the rules write it, else nothing. Nothing the model wrote is kept (P2-T14)."""
    answer = answer_of(rules)
    person = answer["fields"]
    # quoted, it fits, and reads the rules' column
    person["code"] = {"expr": "upper(trim(col(member_id)))", "confidence": 0.9}
    # does not parse
    person["date_of_birth"] = {"expr": "parse_date(col(joined), %d/%m/%Y)", "confidence": 0.9}
    # does not parse; the rules read the same column
    person["email"] = {"expr": "col(email) +", "confidence": 1.0}
    person["job_title"] = {"expr": "upper(", "confidence": 0.9}  # names no column, and the rules have none
    answer["child_mappings"]["membership"]["fields"]["fee_minor"] = {"expr": 'col("fee")', "confidence": 0.9}
    proposal = reconcile(answer, rules, model=MODEL, prompt="v3", **seen)
    fields = proposal.fields["person"]
    assert fields["code"] == FieldProposal(
        'upper(trim(col("member_id")))', rules.fields["person"]["code"].confidence
    )
    assert fields["date_of_birth"] == FieldProposal('parse_date(col("joined"), "%d/%m/%Y")', MODEL_ONLY)
    assert fields["email"] == rules.fields["person"]["email"]
    assert "job_title" not in fields
    assert (
        proposal.fields["membership"]["fee_minor"] == rules.fields["membership"]["fee_minor"]
    )  # text in money
    assert {
        "person.date_of_birth: the model's expression does not fit; its column, written as the rules write it",
        "person.email: the model's expression does not fit; the rules' is used",
        "person.job_title: the model's expression does not fit and is left out",
        "membership.fee_minor: the model's expression does not fit; the rules' is used",
    } <= set(proposal.notes)


def test_a_key_that_does_not_fit_is_the_rules(rules: Proposal, seen: dict[str, Any]) -> None:
    answer = answer_of(rules)
    answer["source_pk"] = "hash_id(col(member_id), %)"
    proposal = reconcile(answer, rules, model=MODEL, prompt="v3", **seen)
    assert (proposal.source_pk, proposal.key_confidence) == (rules.source_pk, rules.key_confidence)
    assert "source key: the model's does not fit; the rules' is used" in proposal.notes
    answer["source_pk"] = "trim(col(member_id))"  # quoted, it reads the rules' column
    assert reconcile(answer, rules, model=MODEL, prompt="v3", **seen).source_pk == 'trim(col("member_id"))'


def test_the_model_does_not_replace_the_key_the_source_declares(
    rules: Proposal, seen: dict[str, Any]
) -> None:
    answer = answer_of(rules)
    answer["source_pk"] = 'hash_id(col("name"), col("email"))'
    guessed = reconcile(answer, rules, model=MODEL, prompt="v3", **seen)
    assert guessed.key_confidence == MODEL_ONLY
    declared = seen | {"dataset": dataclasses.replace(seen["dataset"], key=("member_id",))}
    for found in (rules, None):
        proposal = reconcile(answer, found, model=MODEL, prompt="v3", **declared)
        assert (proposal.source_pk, proposal.key_confidence) == ('trim(col("member_id"))', 1.0)
        assert not any(n.startswith("source key:") for n in proposal.notes)


def test_what_the_model_left_out_is_kept_from_the_rules(rules: Proposal, seen: dict[str, Any]) -> None:
    """Leaving a field out gives no reason: the rules' stays, unless the answer reads its column for something else."""
    answer = answer_of(rules)
    del answer["fields"]["email"], answer["fields"]["phone_e164"]
    answer["fields"]["job_title"] = {
        "expr": 'trim(col("mobile_no"))',
        "confidence": 0.9,
    }  # the phone's column
    proposal = reconcile(answer, rules, model=MODEL, prompt="v3", **seen)
    assert proposal.fields["person"]["email"] == rules.fields["person"]["email"]
    assert "phone_e164" not in proposal.fields["person"]
    assert "person.email: the rules', which the model left out" in proposal.notes
    assert not any(n.startswith("person.phone_e164") for n in proposal.notes)


@pytest.mark.parametrize("whose", ["the rules' kept", "the model's"])
def test_a_reference_to_a_record_not_created_is_left_out(
    whose: str, make: Any, entities: dict[str, EntityDef], india: Locale
) -> None:
    """A reference links a record of the same mapping: when the model reads the parent's column as something else
    and so drops the parent the rules found, its reference goes too, whoever wrote it, or the spec cannot compile."""
    data = make(
        Column("Date", "date", format="%Y-%m-%d"),
        Column("Employee", "text", 0, 3),
        Column("Merchant", "text", 0, 40),
        Column("Amount", "decimal"),
        name="expenses",
    )
    rules = draft(classify(data, entities), data, entities, india)
    assert rules is not None and "party" in rules.children
    answer = answer_of(rules)
    answer["also_creates"] = [c for c in answer["also_creates"] if c != "party"]
    del answer["child_mappings"]["party"]
    answer["fields"]["description"] = {"expr": 'trim(col("Merchant"))', "confidence": 0.9}
    if whose == "the rules' kept":
        del answer["fields"]["party_id"]
    proposal = reconcile(
        answer, rules, model=MODEL, prompt="v3", dataset=data, entities=entities, locale=india
    )
    assert "party" not in proposal.children and "party" not in proposal.fields
    assert "party_id" not in proposal.fields["expense"]
    assert proposal.fields["expense"]["employee_id"].expr == "ref(employee)"  # its record is created
    assert (
        "expense.party_id: it refers to a record this mapping does not create, and is left out"
        in proposal.notes
    )


def test_the_sources_links_stand_whatever_the_model_answers(
    make: Any, entities: dict[str, EntityDef], india: Locale
) -> None:
    """ADR-0193: the source declared which order a line is of; the model only read names, and a reference to another
    table's row that it writes itself fits no field."""
    data = dataclasses.replace(
        make(
            Column("order_id", "integer", 0, 150),
            Column("qty", "integer", 0, 9),
            Column("price", "decimal", 0, 80),
            Column("sku", "text", 0, 80),
            name="order_items",
        ),
        links=(Link("orders", ("order_id",), ("order",), 'trim(col("order_id"))'),),
    )
    rules = draft(classify(data, entities), data, entities, india)
    assert rules is not None and rules.target == "order_line"
    kept = rules.fields["order_line"]["order_id"]
    assert kept == FieldProposal('ref_of(order, "orders", trim(col("order_id")))', 1.0)
    answer = answer_of(rules)
    answer["fields"]["order_id"] = {"expr": 'trim(col("order_id"))', "confidence": 0.2}
    answer["fields"]["product_id"] = {
        "expr": 'ref_of(product, "products", trim(col("sku")))',
        "confidence": 0.99,
    }
    proposal = reconcile(
        answer, rules, model=MODEL, prompt="v4", dataset=data, entities=entities, locale=india
    )
    assert proposal.fields["order_line"]["order_id"] == kept
    assert "product_id" not in proposal.fields["order_line"]
    del answer["fields"]["order_id"]
    left_out = reconcile(
        answer, rules, model=MODEL, prompt="v4", dataset=data, entities=entities, locale=india
    )
    assert left_out.fields["order_line"]["order_id"] == kept
