"""The gateway's flow with the fake provider: policy, prompt, call, check, one repair, metering."""

from __future__ import annotations

import logging
import uuid
from decimal import Decimal
from typing import Any

import pytest

from dcs_model_gateway import (
    Ask,
    InvalidAnswerError,
    LlmNotAllowedError,
    ModelGateway,
    ModelRefusedError,
    Price,
    PromptError,
    ProviderFailedError,
    ProviderUnavailableError,
    Route,
)
from dcs_model_gateway.answers import NO_ANSWER
from dcs_model_gateway.providers import FakeProvider
from dcs_model_gateway.providers.fake import text_reply, tool_reply
from dcs_model_gateway.testing import FixedPolicy, ListMeter

ORG = uuid.UUID("00000000-0000-4000-8000-000000000001")
GLM5_MUMBAI = Route("zai.glm-5", "ap-south-1", Price(Decimal("1.20"), Decimal("3.84")))
OK = {"status": "ok", "echo": "kiwi"}


class StepClock:
    """Each reading is 0.25 s after the previous one."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        self.now += 0.25
        return self.now


def ping(word: str = "kiwi", **kwargs: Any) -> Ask:
    return Ask(org_id=ORG, task="ping", inputs={"word": word}, route=GLM5_MUMBAI, **kwargs)


def gateway(provider: FakeProvider, policy: FixedPolicy, meter: ListMeter) -> ModelGateway:
    return ModelGateway(provider, policy, meter, clock=StepClock())


async def test_a_valid_answer(policy: FixedPolicy, meter: ListMeter) -> None:
    fake = FakeProvider.scripted(tool_reply(OK, tokens_out=20))
    dataset = uuid.uuid4()
    answer = await gateway(fake, policy, meter).ask(ping(dataset_id=dataset))

    assert answer.value == OK
    assert (answer.prompt_version, answer.model, answer.attempts) == ("ping@v1", "zai.glm-5", 1)
    assert (answer.tokens_in, answer.tokens_out, answer.cost_micros) == (1, 20, 78)  # 1 x 1.20 + 20 x 3.84
    assert policy.asked == [ORG]
    (request,) = fake.requests
    assert (request.model, request.region, request.max_output_tokens, request.temperature) == (
        "zai.glm-5",
        "ap-south-1",
        256,
        0.0,
    )
    assert request.user.strip() == 'Answer with status "ok" and echo this word exactly: kiwi'
    assert request.repair is None
    (row,) = meter.calls
    assert (row.org_id, row.task, row.prompt_version, row.provider, row.model, row.region) == (
        ORG,
        "ping",
        "ping@v1",
        "fake",
        "zai.glm-5",
        "ap-south-1",
    )
    assert (row.attempt, row.status, row.tokens_in, row.tokens_out, row.cost_micros) == (1, "ok", 1, 20, 78)
    assert (row.latency_ms, row.dataset_id, row.error) == (250, dataset, None)


@pytest.mark.parametrize("mode", ["off", "self_hosted_only"])
async def test_the_policy_can_forbid_any_call(mode: str, meter: ListMeter) -> None:
    fake = FakeProvider.answering(OK)
    with pytest.raises(LlmNotAllowedError) as caught:
        await gateway(fake, FixedPolicy(mode), meter).ask(ping())  # type: ignore[arg-type]
    assert caught.value.mode == mode
    assert fake.requests == [] and meter.calls == []


async def test_self_hosted_only_allows_a_self_hosted_model(meter: ListMeter) -> None:
    fake = FakeProvider.answering(OK)
    fake.self_hosted = True
    answer = await gateway(fake, FixedPolicy("self_hosted_only"), meter).ask(ping())
    assert answer.value == OK


async def test_one_repair_turn(policy: FixedPolicy, meter: ListMeter) -> None:
    fake = FakeProvider.scripted(
        text_reply("Sure! status is ok", tokens_in=30), tool_reply(OK, tokens_out=10)
    )
    answer = await gateway(fake, policy, meter).ask(ping())
    assert (answer.attempts, answer.tokens_in, answer.tokens_out) == (2, 31, 14)
    assert answer.cost_micros == meter.calls[0].cost_micros + meter.calls[1].cost_micros
    first, second = fake.requests
    assert second.repair is not None and second.repair.problems == (NO_ANSWER,)
    assert second.repair.previous.text == "Sure! status is ok"
    assert (second.system, second.user) == (first.system, first.user)
    assert [(c.attempt, c.status) for c in meter.calls] == [(1, "invalid"), (2, "ok")]


async def test_a_second_bad_answer_goes_to_review(policy: FixedPolicy, meter: ListMeter) -> None:
    fake = FakeProvider.scripted(tool_reply({"status": "fine"}), tool_reply({"status": "ok"}))
    with pytest.raises(InvalidAnswerError) as caught:
        await gateway(fake, policy, meter).ask(ping())
    assert caught.value.problems == ("(root): 'echo' is a required property",)
    first_problems = fake.requests[1].repair.problems  # type: ignore[union-attr]
    assert first_problems == ("(root): 'echo' is a required property", "status: 'ok' was expected")
    assert [(c.attempt, c.status) for c in meter.calls] == [(1, "invalid"), (2, "invalid")]


async def test_a_cut_off_answer_is_repaired(policy: FixedPolicy, meter: ListMeter) -> None:
    fake = FakeProvider.scripted(text_reply('{"status": "o', stop="max_tokens"), tool_reply(OK))
    assert (await gateway(fake, policy, meter).ask(ping())).attempts == 2


async def test_a_refusal_is_not_repaired(policy: FixedPolicy, meter: ListMeter) -> None:
    fake = FakeProvider.scripted(text_reply("", stop="refused", tokens_in=50))
    with pytest.raises(ModelRefusedError):
        await gateway(fake, policy, meter).ask(ping())
    (row,) = meter.calls
    assert (row.status, row.tokens_in, row.cost_micros) == (
        "refused",
        50,
        64,
    )  # 50 x 1.20 + 1 x 3.84, half up


async def test_provider_errors_are_metered_and_raised(policy: FixedPolicy, meter: ListMeter) -> None:
    fake = FakeProvider.scripted(ProviderUnavailableError("ThrottlingException", "slow down"))
    with pytest.raises(ProviderUnavailableError):
        await gateway(fake, policy, meter).ask(ping())
    (row,) = meter.calls
    assert (row.status, row.error, row.tokens_in, row.cost_micros, row.latency_ms) == (
        "error",
        "ThrottlingException",
        0,
        0,
        250,
    )

    meter.calls.clear()
    fake = FakeProvider.scripted(text_reply("no"), ProviderFailedError("AccessDeniedException", "no"))
    with pytest.raises(ProviderFailedError):
        await gateway(fake, policy, meter).ask(ping())
    assert [(c.attempt, c.status, c.error) for c in meter.calls] == [
        (1, "invalid", None),
        (2, "error", "AccessDeniedException"),
    ]


async def test_a_call_that_cannot_be_metered_fails(policy: FixedPolicy) -> None:
    meter = ListMeter(fail=RuntimeError("control db down"))
    with pytest.raises(RuntimeError, match="control db down"):
        await gateway(FakeProvider.answering(OK), policy, meter).ask(ping())


async def test_prompts_are_checked_before_any_call(policy: FixedPolicy, meter: ListMeter) -> None:
    fake = FakeProvider.answering(OK)
    with pytest.raises(PromptError, match="no prompt for task 'classify'"):
        await gateway(fake, policy, meter).ask(Ask(ORG, "classify", {}, GLM5_MUMBAI))
    with pytest.raises(PromptError, match="no prompt ping@v9"):
        await gateway(fake, policy, meter).ask(ping(version=9))
    with pytest.raises(PromptError, match="missing inputs"):
        await gateway(fake, policy, meter).ask(Ask(ORG, "ping", {}, GLM5_MUMBAI))
    assert fake.requests == [] and meter.calls == []


async def test_the_default_registry_and_clock(policy: FixedPolicy, meter: ListMeter) -> None:
    answer = await ModelGateway(FakeProvider.answering(OK), policy, meter).ask(ping())
    assert answer.prompt_version == "ping@v1"
    assert meter.calls[0].latency_ms >= 0


async def test_logs_carry_no_prompt_or_answer_text(
    policy: FixedPolicy, meter: ListMeter, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="dcs_model_gateway")
    secret = "name_7f3a"
    fake = FakeProvider.scripted(
        text_reply(f"echo {secret}"),
        ProviderFailedError("ValidationException", "x"),
    )
    with pytest.raises(ProviderFailedError):
        await gateway(fake, policy, meter).ask(ping(word=secret))
    assert caplog.records
    for record in caplog.records:
        assert secret not in record.getMessage()
        assert secret not in str(record.__dict__)
