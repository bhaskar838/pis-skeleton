"""Amazon Bedrock through the Converse API (boto3 ``bedrock-runtime``), the default provider (plan D3, F2).

- **In the tenant's region only.** The client is made for the region the request names (the tenant's), and model
  IDs with an inference-profile prefix (``global.``, ``us.``, ``eu.``, ``apac.`` ...) are refused: those may route the
  request to other regions.
- **The answer is a tool call.** The request offers one tool, ``answer``, whose input schema is the task's schema,
  and ``toolChoice: any`` makes the model call it. The gateway still checks the answer: these models have no
  guaranteed JSON mode.
- **The tool's schema leaves out what a model's grammar cannot compile** (``UNSUPPORTED``). GLM 5 refuses the whole
  request for ``propertyNames`` or ``uniqueItems`` (P2-T4c). The gateway checks the answer against the prompt's
  full schema, and the repair turn names what is wrong.
- **``maxTokens`` is always set** (from the prompt file), so a request never reserves the model's whole output
  quota.
- **A repair** replays the model's turn (text and tool calls only) and answers its tool call with an error result
  that lists the problems.
- **Errors**: throttling, timeouts and outages are :class:`ProviderUnavailableError` (botocore retries them a few times
  first); everything else is :class:`ProviderFailedError`, with the AWS error code and no message text.

boto3 is synchronous, so each call runs in a thread.
"""

from __future__ import annotations

import asyncio
import re
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

import boto3
from botocore import exceptions as boto_errors
from botocore.config import Config

from dcs_model_gateway.errors import ProviderFailedError, ProviderUnavailableError
from dcs_model_gateway.types import ModelReply, ModelRequest, Stop, repair_instruction

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient

# Inference profiles that may send a request to another region (cross-region inference).
CROSS_REGION = re.compile(r"^(global|us|us-gov|eu|apac|jp|au|ca)\.")
RETRYABLE = frozenset(
    {
        "ThrottlingException",
        "ServiceUnavailableException",
        "ModelTimeoutException",
        "InternalServerException",
        "ModelNotReadyException",
        "ModelErrorException",
    }
)
REFUSED_STOPS = frozenset({"content_filtered", "guardrail_intervened"})
# JSON Schema keywords the models' structured-output grammars do not implement (a 400 for the whole request)
UNSUPPORTED = frozenset({"propertyNames", "uniqueItems"})
# keywords whose value maps names to schemas: the names are kept as they are
NAMED = frozenset({"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"})

ClientFactory = Callable[[str], "BedrockRuntimeClient"]


def default_client(region: str, *, read_timeout_s: int = 120) -> BedrockRuntimeClient:
    config = Config(
        region_name=region,
        retries={"total_max_attempts": 3, "mode": "adaptive"},
        connect_timeout=10,
        read_timeout=read_timeout_s,
    )
    return boto3.session.Session().client("bedrock-runtime", region_name=region, config=config)


def tool_schema(node: Any) -> Any:
    """The schema without the ``UNSUPPORTED`` keywords, at any depth. The keys of ``properties`` and the like are
    names, not keywords: a property called ``uniqueItems`` stays."""
    if isinstance(node, list):
        return [tool_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    kept: dict[str, Any] = {}
    for key, value in node.items():
        if key in UNSUPPORTED:
            continue
        if key in NAMED and isinstance(value, dict):
            kept[key] = {name: tool_schema(schema) for name, schema in value.items()}
        else:
            kept[key] = tool_schema(value)
    return kept


def converse_request(request: ModelRequest) -> dict[str, Any]:
    """The keyword arguments of ``converse`` for ``request``."""
    messages: list[dict[str, Any]] = [{"role": "user", "content": [{"text": request.user}]}]
    if request.repair is not None:
        previous = request.repair.previous
        turn = previous.turn or {"role": "assistant", "content": [{"text": previous.text or "(no answer)"}]}
        messages.append(turn)
        note = repair_instruction(request)
        calls = [block["toolUse"]["toolUseId"] for block in turn["content"] if "toolUse" in block]
        content: list[dict[str, Any]] = [
            {"toolResult": {"toolUseId": call, "content": [{"text": note}], "status": "error"}}
            for call in calls
        ] or [{"text": note}]
        messages.append({"role": "user", "content": content})
    return {
        "modelId": request.model,
        "system": [{"text": request.system}],
        "messages": messages,
        "inferenceConfig": {"maxTokens": request.max_output_tokens, "temperature": request.temperature},
        "toolConfig": {
            "tools": [
                {
                    "toolSpec": {
                        "name": request.tool_name,
                        "description": request.tool_description,
                        "inputSchema": {"json": tool_schema(dict(request.schema))},
                    }
                }
            ],
            "toolChoice": {"any": {}},
        },
    }


def converse_reply(response: dict[str, Any], tool_name: str) -> ModelReply:
    content = response.get("output", {}).get("message", {}).get("content", [])
    kept = [block for block in content if "text" in block or "toolUse" in block]
    tool_input = next(
        (
            block["toolUse"].get("input")
            for block in kept
            if "toolUse" in block and block["toolUse"]["name"] == tool_name
        ),
        None,
    )
    reason = response.get("stopReason")
    stop: Stop = "refused" if reason in REFUSED_STOPS else "max_tokens" if reason == "max_tokens" else "done"
    usage = response.get("usage", {})
    return ModelReply(
        tool_input=tool_input,
        text="".join(block["text"] for block in kept if "text" in block),
        stop=stop,
        tokens_in=int(usage.get("inputTokens", 0)),
        tokens_out=int(usage.get("outputTokens", 0)),
        turn={"role": "assistant", "content": kept},
    )


class BedrockProvider:
    name = "bedrock"
    self_hosted = False

    def __init__(self, client_factory: ClientFactory = default_client) -> None:
        self._factory = client_factory
        self._clients: dict[str, BedrockRuntimeClient] = {}
        self._lock = threading.Lock()

    def _client(self, region: str) -> BedrockRuntimeClient:
        with self._lock:
            client = self._clients.get(region)
            if client is None:
                client = self._clients[region] = self._factory(region)
            return client

    def _converse(self, request: ModelRequest) -> dict[str, Any]:
        client = self._client(request.region)
        return cast(dict[str, Any], client.converse(**converse_request(request)))

    async def complete(self, request: ModelRequest) -> ModelReply:
        if CROSS_REGION.match(request.model):
            raise ProviderFailedError(
                "CrossRegionProfile",
                f"{request.model} may run outside {request.region}; use an in-region model ID",
            )
        try:
            response = await asyncio.to_thread(self._converse, request)
        except boto_errors.ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", "ClientError"))
            if code in RETRYABLE:
                raise ProviderUnavailableError(code, "Bedrock could not answer now") from None
            raise ProviderFailedError(code, "Bedrock refused the request") from None
        except boto_errors.NoCredentialsError:
            raise ProviderFailedError("NoCredentials", "no AWS credentials for Bedrock") from None
        except (
            boto_errors.ConnectionError,
            boto_errors.HTTPClientError,
        ) as exc:  # unreachable, timed out, cut off
            raise ProviderUnavailableError(type(exc).__name__, "Bedrock could not be reached") from None
        except boto_errors.BotoCoreError as exc:
            raise ProviderFailedError(type(exc).__name__, "the Bedrock client failed") from None
        return converse_reply(response, request.tool_name)
