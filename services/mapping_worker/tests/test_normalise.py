"""``normalise_tool@v1`` (P4-T3b, ADR-0129 §2): the model is asked only when it may be, sees the typed name and the
catalog's entries alone, and its answer is kept only when it is one of the entries it was shown, or none."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pytest

from control_api.llm import ModelRoute, RouteError
from dcs_contracts.llm import LlmMode
from dcs_contracts.workflows import CatalogChoice, NormaliseInput, NormaliseResult
from dcs_model_gateway import ModelGateway, ProviderUnavailableError
from dcs_model_gateway.providers.fake import FakeProvider, text_reply, tool_reply
from dcs_model_gateway.testing import FixedPolicy, ListMeter
from dcs_model_gateway.types import ModelReply, ModelRequest
from mapping_worker import normalise
from mapping_worker.worker import dev_model

ORG = uuid.UUID("018f0000-0000-7000-8000-0000000000aa")
CHOICES = [
    CatalogChoice("zoho_books", "Zoho Books"),
    CatalogChoice("zoho_crm", "Zoho CRM"),
    CatalogChoice("quickbooks_online", "QuickBooks Online"),
]


def asked(name: str = "Zoho Bks", candidates: list[CatalogChoice] = CHOICES) -> NormaliseInput:
    return NormaliseInput(str(ORG), "t_abc", name, candidates)


@dataclass
class Ledger:
    mode: LlmMode = "masked"
    route_error: bool = False

    async def llm_mode(self, org_id: uuid.UUID) -> LlmMode:
        assert org_id == ORG
        return self.mode

    async def route(self, org_id: uuid.UUID) -> ModelRoute:
        if self.route_error:
            raise RouteError("no route in ap-south-1")
        return ModelRoute("zai.glm-5", "ap-south-1", Decimal("1.2"), Decimal("3.84"))


def gateway(answer: Any) -> tuple[ModelGateway, list[ModelRequest]]:
    seen: list[ModelRequest] = []

    def respond(request: ModelRequest) -> ModelReply:
        seen.append(request)
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, ModelReply) else tool_reply(answer, request)

    return ModelGateway(FakeProvider(respond), FixedPolicy("masked"), ListMeter()), seen


async def test_the_model_sees_the_typed_name_and_the_entries_and_its_pick_is_kept() -> None:
    gw, seen = gateway({"match": "zoho_books"})
    assert await normalise.suggest(gw, Ledger(), asked()) == NormaliseResult("matched", "zoho_books")
    [request] = seen
    assert "<typed>Zoho Bks</typed>" in request.user
    assert "zoho_books: Zoho Books\nzoho_crm: Zoho CRM\nquickbooks_online: QuickBooks Online" in request.user
    assert request.schema["properties"]["match"]["pattern"] == "^([a-z][a-z0-9_]{1,47}|none)$"


@pytest.mark.parametrize(
    ("answer", "outcome"),
    [
        ({"match": "none"}, NormaliseResult("none")),
        ({"match": "tally_prime"}, NormaliseResult("failed")),  # well formed, but not an entry it was shown
    ],
)
async def test_only_an_entry_it_was_shown_or_none_is_kept(answer: Any, outcome: NormaliseResult) -> None:
    gw, _ = gateway(answer)
    assert await normalise.suggest(gw, Ledger(), asked()) == outcome


async def test_at_most_twenty_entries_are_shown() -> None:
    many = [CatalogChoice(f"entry_{i:02d}", f"Entry {i}") for i in range(25)]
    gw, seen = gateway({"match": "entry_22"})
    assert await normalise.suggest(gw, Ledger(), asked(candidates=many)) == NormaliseResult("failed")
    assert "entry_19: Entry 19" in seen[0].user and "entry_20" not in seen[0].user


@pytest.mark.parametrize(
    ("ledger", "candidates"),
    [(Ledger(mode="off"), CHOICES), (Ledger(route_error=True), CHOICES), (Ledger(), [])],
)
async def test_the_model_is_not_asked_when_it_may_not_be(
    ledger: Ledger, candidates: list[CatalogChoice]
) -> None:
    gw, seen = gateway({"match": "zoho_books"})
    assert await normalise.suggest(gw, ledger, asked(candidates=candidates)) == NormaliseResult("skipped")
    assert seen == []


async def test_a_name_that_looks_personal_never_reaches_the_model() -> None:
    gw, seen = gateway({"match": "zoho_books"})
    found = await normalise.suggest(gw, Ledger(), asked(name="priya.sharma@example.com"))
    assert found == NormaliseResult("skipped") and seen == []


@pytest.mark.parametrize(
    "answer",
    [
        ProviderUnavailableError("throttled", "try again later"),
        text_reply("I think it is Zoho Books."),  # no answer tool, and none after the repair turn
        {"match": "Zoho Books"},  # not an ID: refused, and again after the repair turn
    ],
)
async def test_the_plan_goes_on_whatever_the_model_does(answer: Any) -> None:
    gw, _ = gateway(answer)
    assert await normalise.suggest(gw, Ledger(), asked()) == NormaliseResult("failed")


async def test_a_spent_budget_asks_nothing() -> None:
    seen: list[ModelRequest] = []

    def respond(request: ModelRequest) -> ModelReply:
        seen.append(request)
        return tool_reply({"match": "none"}, request)

    gw = ModelGateway(FakeProvider(respond), FixedPolicy("masked", budget=0), ListMeter())
    assert await normalise.suggest(gw, Ledger(), asked()) == NormaliseResult("skipped")
    assert seen == []


@pytest.mark.parametrize(
    ("typed", "match"),
    [("ZohoBooks", "zoho_books"), ("quick books  online", "quickbooks_online"), ("Dukaan", "none")],
)
async def test_the_dev_models_stand_in_folds_case_and_spaces_only(typed: str, match: str) -> None:
    gw = ModelGateway(FakeProvider(dev_model), FixedPolicy("masked"), ListMeter())
    expected = NormaliseResult("none") if match == "none" else NormaliseResult("matched", match)
    assert await normalise.suggest(gw, Ledger(), asked(name=typed)) == expected
