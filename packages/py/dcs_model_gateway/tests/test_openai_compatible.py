"""The OpenAI-compatible adapter (ADR-0056) against a mock transport: the request it sends, the answer through the
gateway, the repair turn, refusals and cut-offs, errors as codes, and the regions it may serve."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import httpx
import pytest

from dcs_model_gateway import (
    Ask,
    ModelGateway,
    ModelRefusedError,
    Price,
    ProviderFailedError,
    ProviderUnavailableError,
    Route,
)
from dcs_model_gateway.providers import OpenAICompatibleProvider
from dcs_model_gateway.providers.openai_compatible import tool_arguments
from dcs_model_gateway.testing import FixedPolicy, ListMeter

ORG = uuid.UUID("00000000-0000-4000-8000-000000000001")
ROUTE = Route("zai.glm-5", "ap-south-1", Price(Decimal("1.20"), Decimal("3.84")))
URL = "https://llm.example.internal/v1"
KEY = "sk-test-not-a-real-key"
OK = {"status": "ok", "echo": "kiwi"}


def completion(
    arguments: str | None, *, finish: str = "tool_calls", content: str = "", **message: Any
) -> Any:
    calls = [{"id": "call_1", "type": "function", "function": {"name": "answer", "arguments": arguments}}]
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": content,
                    **({"tool_calls": calls} if arguments else {}),
                    **message,
                },
                "finish_reason": finish,
            }
        ],
        "usage": {"prompt_tokens": 120, "completion_tokens": 30},
    }


class Endpoint:
    """Answers each request with the next of ``replies`` (a body, a status code or an exception) and keeps it."""

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, int):
            return httpx.Response(reply, json={"error": {"message": "the provider's own words, never kept"}})
        if isinstance(reply, str):
            return httpx.Response(200, text=reply)
        return httpx.Response(200, json=reply)

    def body(self, i: int = 0) -> Any:
        return json.loads(self.requests[i].content)


def provider(endpoint: Callable[[httpx.Request], httpx.Response], **kwargs: Any) -> OpenAICompatibleProvider:
    options: dict[str, Any] = {"api_key": KEY} | kwargs
    return OpenAICompatibleProvider(URL, ["ap-south-1"], transport=httpx.MockTransport(endpoint), **options)


def ask() -> Ask:
    return Ask(org_id=ORG, task="ping", inputs={"word": "kiwi"}, route=ROUTE)


async def test_the_request_and_the_answer(meter: ListMeter) -> None:
    endpoint = Endpoint(completion(tool_arguments(OK)))
    answer = await ModelGateway(provider(endpoint), FixedPolicy(), meter).ask(ask())
    assert answer.value == OK and (answer.tokens_in, answer.tokens_out) == (120, 30)
    [sent] = endpoint.requests
    assert str(sent.url) == f"{URL}/chat/completions" and sent.headers["Authorization"] == f"Bearer {KEY}"
    body = endpoint.body()
    assert (body["model"], body["max_tokens"], body["temperature"]) == ("zai.glm-5", 256, 0.0)
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert (
        body["tools"][0]["function"]["name"] == "answer"
        and body["tools"][0]["function"]["parameters"]["type"]
    )
    assert body["tool_choice"] == {"type": "function", "function": {"name": "answer"}}
    [row] = meter.calls
    assert (row.provider, row.status, row.tokens_in) == ("openai_compatible", "ok", 120)


async def test_a_repair_answers_the_tool_call(meter: ListMeter) -> None:
    endpoint = Endpoint(completion(tool_arguments({"status": "maybe"})), completion(tool_arguments(OK)))
    answer = await ModelGateway(provider(endpoint), FixedPolicy(), meter).ask(ask())
    assert answer.attempts == 2
    messages = endpoint.body(1)["messages"]
    assert [m["role"] for m in messages] == ["system", "user", "assistant", "tool"]
    assert messages[2]["tool_calls"][0]["id"] == "call_1" and messages[3]["tool_call_id"] == "call_1"
    assert "does not fit the required schema" in messages[3]["content"]


async def test_a_repair_without_a_tool_call_is_a_user_turn(meter: ListMeter) -> None:
    endpoint = Endpoint(
        completion(None, finish="stop", content="I think it is ok"), completion(tool_arguments(OK))
    )
    await ModelGateway(provider(endpoint), FixedPolicy(), meter).ask(ask())
    messages = endpoint.body(1)["messages"]
    assert [m["role"] for m in messages] == ["system", "user", "assistant", "user"]
    assert messages[2]["content"] == "I think it is ok" and "tool_calls" not in messages[2]


@pytest.mark.parametrize(
    "reply",
    [completion(None, finish="content_filter"), completion(None, finish="stop", refusal="I cannot help")],
)
async def test_refusals(meter: ListMeter, reply: Any) -> None:
    with pytest.raises(ModelRefusedError):
        await ModelGateway(provider(Endpoint(reply)), FixedPolicy(), meter).ask(ask())
    assert meter.calls[0].status == "refused"


async def test_a_cut_off_answer_is_repaired(meter: ListMeter) -> None:
    endpoint = Endpoint(completion(tool_arguments(OK)[:10], finish="length"), completion(tool_arguments(OK)))
    assert (await ModelGateway(provider(endpoint), FixedPolicy(), meter).ask(ask())).attempts == 2


@pytest.mark.parametrize(
    ("reply", "error", "code"),
    [
        (429, ProviderUnavailableError, "HTTP429"),
        (503, ProviderUnavailableError, "HTTP503"),
        (400, ProviderFailedError, "HTTP400"),
        (401, ProviderFailedError, "HTTP401"),
        (httpx.ReadTimeout("slow"), ProviderUnavailableError, "ReadTimeout"),
        (httpx.ConnectError("no route"), ProviderUnavailableError, "ConnectError"),
        ("<html>gateway</html>", ProviderFailedError, "BadResponse"),
        ([1, 2], ProviderFailedError, "BadResponse"),
    ],
)
async def test_errors_are_codes(meter: ListMeter, reply: Any, error: type[Exception], code: str) -> None:
    with pytest.raises(error) as caught:
        await ModelGateway(provider(Endpoint(reply)), FixedPolicy(), meter).ask(ask())
    assert caught.value.code == code  # type: ignore[attr-defined]
    assert "never kept" not in str(caught.value) and meter.calls[0].error == code


async def test_only_the_regions_it_serves(meter: ListMeter) -> None:
    endpoint = Endpoint()
    london = Ask(
        org_id=ORG, task="ping", inputs={"word": "kiwi"}, route=Route("zai.glm-5", "eu-west-2", ROUTE.price)
    )
    with pytest.raises(ProviderFailedError) as caught:
        await ModelGateway(provider(endpoint), FixedPolicy(), meter).ask(london)
    assert caught.value.code == "RegionNotServed" and endpoint.requests == []


def test_the_endpoint_is_named_with_care() -> None:
    p = provider(Endpoint(), api_key=None, self_hosted=True)
    assert p.self_hosted and p.name == "openai_compatible" and KEY not in repr(provider(Endpoint()))
    assert OpenAICompatibleProvider("http://localhost:8000/v1", ["ap-south-1"]).regions == {"ap-south-1"}
    assert OpenAICompatibleProvider("http://127.0.0.1:8000/v1", ["ap-south-1"]).regions == {"ap-south-1"}
    for insecure in (
        "http://llm.example.internal/v1",
        "http://localhost.example.com/v1",
        "ftp://localhost/v1",
        "/v1",
    ):
        with pytest.raises(ValueError, match="https"):
            OpenAICompatibleProvider(insecure, ["ap-south-1"])
    with pytest.raises(ValueError, match="regions"):
        OpenAICompatibleProvider(URL, [])


async def test_no_key_no_header(meter: ListMeter) -> None:
    endpoint = Endpoint(completion(tool_arguments(OK)))
    await ModelGateway(provider(endpoint, api_key=None), FixedPolicy(), meter).ask(ask())
    assert "Authorization" not in endpoint.requests[0].headers
