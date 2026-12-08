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
    SAMPLE_CHARS,
    TASK,
    answer_of,
    echo_draft,
    inputs,
    reconcile,
    samples,
)
from mapping_worker.proposal import Proposal
from mapping_worker.rules import draft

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
    assert shown["name"] == "members" and shown["rows"] == 400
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
    assert candidates == ["person", "membership", "party", "location"]  # target, child, then two rivals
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
    assert prompt.id == "map_fields@v2" and prompt.max_output_tokens == 8000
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
