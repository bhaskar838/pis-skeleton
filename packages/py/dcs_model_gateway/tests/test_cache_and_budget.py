"""The response cache and the monthly budget (ADR-0056): a repeated prompt is answered without a call, per organisation
and model; a spent budget stops calls but not cached answers."""

from __future__ import annotations

import logging
import uuid
from decimal import Decimal

import pytest

from dcs_model_gateway import Ask, BudgetSpentError, LlmNotAllowedError, ModelGateway, Price, Route, cache_key
from dcs_model_gateway.providers import FakeProvider
from dcs_model_gateway.registry import builtin
from dcs_model_gateway.testing import FixedPolicy, ListMeter, MemoryCache

ORG = uuid.UUID("00000000-0000-4000-8000-000000000001")
OTHER = uuid.UUID("00000000-0000-4000-8000-000000000002")
GLM5 = Route("zai.glm-5", "ap-south-1", Price(Decimal("1.20"), Decimal("3.84")))
KIMI = Route("moonshotai.kimi-k2.5", "ap-south-1", Price(Decimal("0.72"), Decimal("3.6")))
OK = {"status": "ok", "echo": "kiwi"}


def ping(org: uuid.UUID = ORG, route: Route = GLM5, word: str = "kiwi") -> Ask:
    return Ask(org_id=org, task="ping", inputs={"word": word}, route=route)


def gateway(
    fake: FakeProvider, policy: FixedPolicy, meter: ListMeter, cache: MemoryCache | None
) -> ModelGateway:
    return ModelGateway(fake, policy, meter, cache=cache)


async def test_a_repeated_prompt_is_answered_from_the_cache(policy: FixedPolicy, meter: ListMeter) -> None:
    fake, cache = FakeProvider.answering(OK), MemoryCache()
    first = await gateway(fake, policy, meter, cache).ask(ping())
    assert (first.cached, first.attempts) == (False, 1) and len(cache.entries) == 1
    again = await gateway(fake, policy, meter, cache).ask(ping())
    assert again.value == OK
    assert (again.cached, again.attempts, again.tokens_in, again.tokens_out, again.cost_micros) == (
        True,
        0,
        0,
        0,
        0,
    )
    assert (again.prompt_version, again.model) == ("ping@v1", "zai.glm-5")
    assert len(fake.requests) == 1 and len(meter.calls) == 1  # one call, metered once

    await gateway(fake, policy, meter, cache).ask(ping(org=OTHER))  # another organisation: its own answer
    await gateway(fake, policy, meter, cache).ask(ping(route=KIMI))  # another model
    await gateway(fake, policy, meter, cache).ask(ping(word="lime"))  # another prompt
    assert len(fake.requests) == 4 and len(cache.entries) == 4


def test_the_key_is_the_prompt_the_model_and_the_text() -> None:
    prompt = builtin().get("ping")
    key = cache_key(prompt, "zai.glm-5", "system", "user")
    assert len(key) == 64 and key == cache_key(prompt, "zai.glm-5", "system", "user")
    assert len({key, cache_key(prompt, "deepseek.v3.2", "system", "user"), cache_key(prompt, "zai.glm-5", "s", "user"),
                cache_key(prompt, "zai.glm-5", "system", "u")}) == 4  # fmt: skip


async def test_a_cached_answer_that_no_longer_fits_is_not_used(policy: FixedPolicy, meter: ListMeter) -> None:
    fake, cache = FakeProvider.answering(OK), MemoryCache()
    await gateway(fake, policy, meter, cache).ask(ping())
    (entry,) = cache.entries
    cache.entries[entry] = {"status": "maybe"}
    assert (await gateway(fake, policy, meter, cache).ask(ping())).cached is False
    assert len(fake.requests) == 2 and cache.entries[entry] == OK


async def test_an_answer_the_cache_cannot_keep_is_still_returned(
    policy: FixedPolicy, meter: ListMeter, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="dcs_model_gateway")
    cache = MemoryCache(fail=RuntimeError("the database is away"))
    answer = await gateway(FakeProvider.answering(OK), policy, meter, cache).ask(ping())
    assert answer.value == OK
    [record] = caplog.records
    assert record.getMessage() == "llm answer not cached" and record.__dict__["error"] == "RuntimeError"


async def test_a_spent_budget_stops_calls_not_cached_answers(meter: ListMeter) -> None:
    fake, cache = FakeProvider.answering(OK), MemoryCache()
    await gateway(fake, FixedPolicy(), meter, cache).ask(ping())
    spent = FixedPolicy(budget=0)
    assert (await gateway(fake, spent, meter, cache).ask(ping())).cached is True
    with pytest.raises(BudgetSpentError, match="monthly LLM budget is spent"):
        await gateway(fake, spent, meter, cache).ask(ping(word="lime"))
    with pytest.raises(BudgetSpentError):
        await gateway(fake, FixedPolicy(budget=-5), meter, None).ask(ping())
    assert len(fake.requests) == 1 and len(meter.calls) == 1


async def test_without_llm_processing_not_even_the_cache_answers(meter: ListMeter) -> None:
    fake, cache = FakeProvider.answering(OK), MemoryCache()
    await gateway(fake, FixedPolicy(), meter, cache).ask(ping())
    with pytest.raises(LlmNotAllowedError):
        await gateway(fake, FixedPolicy(mode="off"), meter, cache).ask(ping())
