"""An OpenAI-compatible endpoint through its Chat Completions API (plan D3, ADR-0056): vLLM, Groq, a later copy of
the open model that DCS runs itself.

- **In the regions it serves only.** An endpoint is one deployment, somewhere. The deployment names the regions whose
  data may go there (``DCS_LLM_ENDPOINT_REGIONS``). A request for any other region is refused before anything is
  sent, as Bedrock refuses a cross-region profile.
- **The model ID is DCS's**: the panel's mapping model (``zai.glm-5``). The endpoint must serve the model under that
  name (vLLM: ``--served-model-name``).
- **The answer is a tool call.** The request offers one function, ``answer``, whose parameters are the task's schema,
  and ``tool_choice`` names it. The gateway checks the answer whatever the endpoint did.
- **``max_tokens`` is always set** (from the prompt file).
- **A repair** replays the assistant's message and answers each tool call with a ``tool`` message that lists the
  problems.
- **Errors**: HTTP 408, 409, 429 and 5xx, timeouts and network failures are :class:`ProviderUnavailableError` (the
  mapping activity asks again later); any other status is :class:`ProviderFailedError`. Codes only (``HTTP429``,
  ``ConnectTimeout``), never a response body.
- **The key** (``DCS_LLM_API_KEY``) goes in the ``Authorization`` header and nowhere else.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

import httpx

from dcs_model_gateway.errors import ProviderFailedError, ProviderUnavailableError
from dcs_model_gateway.types import ModelReply, ModelRequest, Stop, repair_instruction

RETRYABLE_STATUS = frozenset({408, 409, 429, 500, 502, 503, 504, 529})
TIMEOUT = httpx.Timeout(120.0, connect=10.0)
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def chat_request(request: ModelRequest) -> dict[str, Any]:
    """The JSON body of ``POST /chat/completions`` for ``request``."""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": request.system},
        {"role": "user", "content": request.user},
    ]
    if request.repair is not None:
        previous = request.repair.previous
        turn = previous.turn or {"role": "assistant", "content": previous.text or "(no answer)"}
        messages.append(turn)
        note = repair_instruction(request)
        calls = [call["id"] for call in turn.get("tool_calls") or []]
        messages += [{"role": "tool", "tool_call_id": call, "content": note} for call in calls] or [
            {"role": "user", "content": note}
        ]
    return {
        "model": request.model,
        "messages": messages,
        "max_tokens": request.max_output_tokens,
        "temperature": request.temperature,
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": request.tool_name,
                    "description": request.tool_description,
                    "parameters": dict(request.schema),
                },
            }
        ],
        "tool_choice": {"type": "function", "function": {"name": request.tool_name}},
    }


def chat_reply(body: dict[str, Any], tool_name: str) -> ModelReply:
    choice = (body.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    calls = [c for c in message.get("tool_calls") or [] if isinstance(c, dict)]
    arguments = next(
        (
            (c.get("function") or {}).get("arguments")
            for c in calls
            if (c.get("function") or {}).get("name") == tool_name
        ),
        None,
    )
    reason = choice.get("finish_reason")
    stop: Stop = (
        "refused"
        if reason == "content_filter" or message.get("refusal")
        else "max_tokens"
        if reason == "length"
        else "done"
    )
    usage = body.get("usage") or {}
    turn: dict[str, Any] = {"role": "assistant", "content": message.get("content") or ""}
    if calls:
        turn["tool_calls"] = calls
    return ModelReply(
        tool_input=arguments,  # JSON text; the gateway parses and checks it
        text=message.get("content") or "",
        stop=stop,
        tokens_in=int(usage.get("prompt_tokens") or 0),
        tokens_out=int(usage.get("completion_tokens") or 0),
        turn=turn,
    )


class OpenAICompatibleProvider:
    name = "openai_compatible"

    def __init__(
        self,
        base_url: str,
        regions: Iterable[str],
        *,
        api_key: str | None = None,
        self_hosted: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not _secure(base_url):
            raise ValueError("an OpenAI-compatible endpoint is reached over https (or http on localhost)")
        self.regions = frozenset(regions)
        if not self.regions:
            raise ValueError("name the regions whose data may go to this endpoint")
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._self_hosted = self_hosted
        self._transport = transport

    @property
    def self_hosted(self) -> bool:
        return self._self_hosted

    def __repr__(self) -> str:  # never the key
        return f"OpenAICompatibleProvider({self._url!r}, regions={sorted(self.regions)})"

    async def complete(self, request: ModelRequest) -> ModelReply:
        if request.region not in self.regions:
            raise ProviderFailedError(
                "RegionNotServed", f"this endpoint does not serve {request.region}; its data stays out"
            )
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT, transport=self._transport) as client:
                response = await client.post(self._url, json=chat_request(request), headers=self._headers)
        except httpx.TimeoutException as exc:
            raise ProviderUnavailableError(
                type(exc).__name__, "the endpoint did not answer in time"
            ) from None
        except httpx.TransportError as exc:  # unreachable, cut off
            raise ProviderUnavailableError(type(exc).__name__, "the endpoint could not be reached") from None
        if response.status_code in RETRYABLE_STATUS:
            raise ProviderUnavailableError(f"HTTP{response.status_code}", "the endpoint could not answer now")
        if response.status_code != 200:
            raise ProviderFailedError(f"HTTP{response.status_code}", "the endpoint refused the request")
        try:
            body = response.json()
        except ValueError:
            raise ProviderFailedError("BadResponse", "the endpoint's answer is not JSON") from None
        if not isinstance(body, dict):
            raise ProviderFailedError("BadResponse", "the endpoint's answer is not a completion")
        return chat_reply(body, request.tool_name)


def _secure(base_url: str) -> bool:
    """https anywhere; plain http only to this machine, so the key never crosses a network in clear."""
    parts = urlsplit(base_url)
    if not parts.hostname:
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in LOCAL_HOSTS)


def tool_arguments(value: Any) -> str:
    """A value as the endpoint writes a tool call's arguments (for tests and recorded replies)."""
    return json.dumps(value, ensure_ascii=False)
