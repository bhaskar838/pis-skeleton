"""The Bedrock adapter against botocore's Stubber: every request is checked against the Converse API model that ships
with botocore, and no call leaves the machine (no cost)."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from botocore import exceptions as boto_errors
from botocore.stub import Stubber

from dcs_model_gateway import ModelRequest, ProviderFailedError, ProviderUnavailableError
from dcs_model_gateway.providers import BedrockProvider
from dcs_model_gateway.providers.bedrock import converse_request, default_client, tool_schema
from dcs_model_gateway.registry import builtin
from dcs_model_gateway.types import ModelReply, Repair

SCHEMA = {"type": "object", "required": ["status"], "properties": {"status": {"const": "ok"}}}
REQUEST = ModelRequest(
    model="zai.glm-5",
    region="ap-south-1",
    system="You are the health check.",
    user="Answer with status ok.",
    tool_description="Answer the health check.",
    schema=SCHEMA,
    max_output_tokens=256,
    temperature=0.0,
)
TOOL_CONFIG = {
    "tools": [
        {
            "toolSpec": {
                "name": "answer",
                "description": "Answer the health check.",
                "inputSchema": {"json": SCHEMA},
            }
        }
    ],
    "toolChoice": {"any": {}},
}


def response(
    content: list[dict[str, Any]], stop: str = "tool_use", tokens: tuple[int, int] = (40, 12)
) -> dict[str, Any]:
    return {
        "output": {"message": {"role": "assistant", "content": content}},
        "stopReason": stop,
        "usage": {"inputTokens": tokens[0], "outputTokens": tokens[1], "totalTokens": sum(tokens)},
        "metrics": {"latencyMs": 321},
    }


TOOL_USE = {"toolUse": {"toolUseId": "tooluse_1", "name": "answer", "input": {"status": "ok"}}}


@pytest.fixture
def stubbed() -> Iterator[tuple[BedrockProvider, Stubber, list[str]]]:
    session = boto3.session.Session(
        aws_access_key_id="test", aws_secret_access_key="test", region_name="ap-south-1"
    )
    client = session.client("bedrock-runtime", region_name="ap-south-1")
    regions: list[str] = []

    def factory(region: str) -> Any:
        regions.append(region)
        return client

    with Stubber(client) as stubber:
        yield BedrockProvider(factory), stubber, regions
        stubber.assert_no_pending_responses()


async def test_a_tool_call_answer(stubbed: tuple[BedrockProvider, Stubber, list[str]]) -> None:
    provider, stubber, regions = stubbed
    content = [
        {"reasoningContent": {"reasoningText": {"text": "thinking"}}},
        {"text": "Calling the tool."},
        TOOL_USE,
    ]
    expected = {
        "modelId": "zai.glm-5",
        "system": [{"text": "You are the health check."}],
        "messages": [{"role": "user", "content": [{"text": "Answer with status ok."}]}],
        "inferenceConfig": {"maxTokens": 256, "temperature": 0.0},
        "toolConfig": TOOL_CONFIG,
    }
    stubber.add_response("converse", response(content), expected)
    stubber.add_response("converse", response(content), expected)
    reply = await provider.complete(REQUEST)
    assert (reply.tool_input, reply.text, reply.stop) == ({"status": "ok"}, "Calling the tool.", "done")
    assert (reply.tokens_in, reply.tokens_out) == (40, 12)
    assert reply.turn == {
        "role": "assistant",
        "content": [{"text": "Calling the tool."}, TOOL_USE],
    }  # no reasoning
    await provider.complete(REQUEST)
    assert regions == ["ap-south-1"]  # one client per region, reused
    assert (provider.name, provider.self_hosted) == ("bedrock", False)


@pytest.mark.parametrize(
    ("stop", "content", "expected"),
    [
        ("end_turn", [{"text": '{"status": "ok"}'}], ("done", None)),
        ("max_tokens", [{"text": '{"status": "o'}], ("max_tokens", None)),
        ("content_filtered", [], ("refused", None)),
        ("guardrail_intervened", [{"text": "Blocked."}], ("refused", None)),
        (
            "tool_use",
            [{"toolUse": {"toolUseId": "t", "name": "other_tool", "input": {"x": 1}}}],
            ("done", None),
        ),
    ],
)
async def test_stop_reasons(
    stubbed: tuple[BedrockProvider, Stubber, list[str]],
    stop: str,
    content: list[dict[str, Any]],
    expected: tuple[str, Any],
) -> None:
    provider, stubber, _ = stubbed
    stubber.add_response("converse", response(content, stop))
    reply = await provider.complete(REQUEST)
    assert (reply.stop, reply.tool_input) == expected


async def test_a_repair_answers_the_tool_call_with_the_problems(
    stubbed: tuple[BedrockProvider, Stubber, list[str]],
) -> None:
    provider, stubber, _ = stubbed
    bad_call = {"toolUse": {"toolUseId": "tooluse_9", "name": "answer", "input": {"status": "maybe"}}}
    previous = ModelReply(
        {"status": "maybe"}, "", "done", 40, 12, turn={"role": "assistant", "content": [bad_call]}
    )
    request = dataclasses.replace(REQUEST, repair=Repair(previous, ("status: 'ok' was expected",)))
    note = (
        "That answer does not fit the required schema:\n- status: 'ok' was expected\n"
        "Call the answer tool again with a complete, corrected answer."
    )
    expected = converse_request(REQUEST) | {
        "messages": [
            {"role": "user", "content": [{"text": "Answer with status ok."}]},
            {"role": "assistant", "content": [bad_call]},
            {
                "role": "user",
                "content": [
                    {"toolResult": {"toolUseId": "tooluse_9", "content": [{"text": note}], "status": "error"}}
                ],
            },
        ]
    }
    stubber.add_response("converse", response([TOOL_USE]), expected)
    assert (await provider.complete(request)).tool_input == {"status": "ok"}


def test_a_repair_after_text_or_a_fake_turn() -> None:
    text_turn = {"role": "assistant", "content": [{"text": "Sorry."}]}
    after_text = converse_request(
        dataclasses.replace(
            REQUEST, repair=Repair(ModelReply(None, "Sorry.", "done", 1, 1, turn=text_turn), ("p",))
        )
    )
    assert after_text["messages"][1] == text_turn
    assert after_text["messages"][2]["content"][0]["text"].startswith("That answer does not fit")
    no_turn = converse_request(
        dataclasses.replace(REQUEST, repair=Repair(ModelReply(None, "", "done", 1, 1), ("p",)))
    )
    assert no_turn["messages"][1] == {"role": "assistant", "content": [{"text": "(no answer)"}]}


@pytest.mark.parametrize(
    ("code", "error"),
    [
        ("ThrottlingException", ProviderUnavailableError),
        ("ServiceUnavailableException", ProviderUnavailableError),
        ("ModelTimeoutException", ProviderUnavailableError),
        ("InternalServerException", ProviderUnavailableError),
        ("ModelNotReadyException", ProviderUnavailableError),
        ("ModelErrorException", ProviderUnavailableError),
        ("AccessDeniedException", ProviderFailedError),
        ("ValidationException", ProviderFailedError),
        ("ResourceNotFoundException", ProviderFailedError),
        ("ServiceQuotaExceededException", ProviderFailedError),
    ],
)
async def test_aws_errors(
    stubbed: tuple[BedrockProvider, Stubber, list[str]], code: str, error: type[Exception]
) -> None:
    provider, stubber, _ = stubbed
    stubber.add_client_error("converse", service_error_code=code, service_message="details we never repeat")
    with pytest.raises(error) as caught:
        await provider.complete(REQUEST)
    assert caught.value.code == code  # type: ignore[attr-defined]
    assert "details we never repeat" not in str(caught.value)


class Raising:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    def converse(self, **_: Any) -> Any:
        raise self.exc


@pytest.mark.parametrize(
    ("exc", "error", "code"),
    [
        (boto_errors.NoCredentialsError(), ProviderFailedError, "NoCredentials"),
        (
            boto_errors.EndpointConnectionError(endpoint_url="https://x"),
            ProviderUnavailableError,
            "EndpointConnectionError",
        ),
        (
            boto_errors.ReadTimeoutError(endpoint_url="https://x"),
            ProviderUnavailableError,
            "ReadTimeoutError",
        ),
        (boto_errors.ParamValidationError(report="bad"), ProviderFailedError, "ParamValidationError"),
    ],
)
async def test_client_errors(exc: Exception, error: type[Exception], code: str) -> None:
    provider = BedrockProvider(lambda region: Raising(exc))  # type: ignore[arg-type,return-value]
    with pytest.raises(error) as caught:
        await provider.complete(REQUEST)
    assert caught.value.code == code  # type: ignore[attr-defined]


@pytest.mark.parametrize("model", ["global.zai.glm-5", "us.zai.glm-5", "eu.x", "apac.y", "jp.z", "us-gov.m"])
async def test_a_route_that_may_leave_the_region_is_refused(model: str) -> None:
    calls: list[str] = []
    provider = BedrockProvider(lambda region: calls.append(region))  # type: ignore[arg-type,func-returns-value]
    with pytest.raises(ProviderFailedError, match="CrossRegionProfile"):
        await provider.complete(dataclasses.replace(REQUEST, model=model))
    assert calls == []


def test_the_default_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    client = default_client("eu-west-2")
    assert client.meta.region_name == "eu-west-2"
    assert client.meta.config.read_timeout == 120
    assert client.meta.config.retries == {"total_max_attempts": 3, "mode": "adaptive"}


def test_the_tool_schema_leaves_out_what_the_grammar_cannot_compile() -> None:
    """GLM 5 refuses a whole request whose tool schema has ``propertyNames`` or ``uniqueItems`` (P2-T4c). The
    gateway still checks the answer against the full schema."""
    schema = {
        "type": "object",
        "properties": {
            "uniqueItems": {"type": "array", "uniqueItems": True, "items": {"type": "string"}},
            "fields": {"type": "object", "propertyNames": {"pattern": "^[a-z]+$"}},
        },
        "$defs": {"propertyNames": {"type": "string"}},
        "anyOf": [{"uniqueItems": False}],
    }
    assert tool_schema(schema) == {
        "type": "object",
        "properties": {  # names, not keywords: they stay
            "uniqueItems": {"type": "array", "items": {"type": "string"}},
            "fields": {"type": "object"},
        },
        "$defs": {"propertyNames": {"type": "string"}},
        "anyOf": [{}],
    }
    sent = converse_request(dataclasses.replace(REQUEST, schema=builtin().get("map_fields").schema))
    text = str(sent["toolConfig"]["tools"][0]["toolSpec"]["inputSchema"]["json"])
    assert "propertyNames" not in text and "uniqueItems" not in text
