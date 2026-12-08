"""The fake provider: deterministic answers for dev and CI (plan D3), from code or from recorded replies.

- :meth:`FakeProvider.answering` always calls the answer tool with a given value (or a function of the request).
- :meth:`FakeProvider.scripted` plays a list of replies and errors in order, for the repair and failure paths.
- :meth:`FakeProvider.replaying` answers from a :class:`Cassette` of replies a real model gave, keyed by a
  fingerprint of the request; :class:`RecordingProvider` writes one while a real provider answers (the P2
  benchmark records once, CI replays for free).

Token counts are estimated (a quarter of the characters) unless a reply says otherwise. Nothing here makes a
network call.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from dcs_model_gateway.errors import ProviderFailedError
from dcs_model_gateway.providers.base import Provider
from dcs_model_gateway.types import ModelReply, ModelRequest, Stop

Responder = Callable[[ModelRequest], ModelReply]


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def tool_reply(
    value: Any, request: ModelRequest | None = None, *, tokens_out: int | None = None
) -> ModelReply:
    """The model called the answer tool with ``value``."""
    tokens_in = estimate_tokens(request.system + request.user) if request is not None else 1
    out = tokens_out if tokens_out is not None else estimate_tokens(json.dumps(value))
    return ModelReply(tool_input=value, text="", stop="done", tokens_in=tokens_in, tokens_out=out)


def text_reply(text: str, *, stop: Stop = "done", tokens_in: int = 1) -> ModelReply:
    """The model wrote text instead of calling the tool (or was cut off, or refused)."""
    return ModelReply(
        tool_input=None, text=text, stop=stop, tokens_in=tokens_in, tokens_out=estimate_tokens(text)
    )


def fingerprint(request: ModelRequest) -> str:
    """What makes two requests the same: everything sent, except the region (the same model answers alike there)."""
    repair = request.repair
    body = {
        "model": request.model,
        "system": request.system,
        "user": request.user,
        "tool": [request.tool_name, request.tool_description, request.schema],
        "max_output_tokens": request.max_output_tokens,
        "temperature": request.temperature,
        "repair": None
        if repair is None
        else {
            "problems": list(repair.problems),
            "previous": [repair.previous.tool_input, repair.previous.text, repair.previous.stop],
        },
    }
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class Cassette:
    """Recorded replies in a JSON file: fingerprint → reply (no request text is stored, only its hash)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.entries: dict[str, dict[str, Any]] = (
            json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        )

    def get(self, request: ModelRequest) -> ModelReply | None:
        entry = self.entries.get(fingerprint(request))
        if entry is None:
            return None
        return ModelReply(
            tool_input=entry["tool_input"],
            text=entry["text"],
            stop=entry["stop"],
            tokens_in=entry["tokens_in"],
            tokens_out=entry["tokens_out"],
        )

    def put(self, request: ModelRequest, reply: ModelReply) -> None:
        self.entries[fingerprint(request)] = {
            "tool_input": reply.tool_input,
            "text": reply.text,
            "stop": reply.stop,
            "tokens_in": reply.tokens_in,
            "tokens_out": reply.tokens_out,
        }
        self.save()

    def save(self) -> None:
        text = json.dumps(self.entries, sort_keys=True, indent=1, ensure_ascii=False)
        self.path.write_text(text + "\n", encoding="utf-8", newline="\n")


class FakeProvider:
    name = "fake"
    self_hosted = False

    def __init__(self, responder: Responder) -> None:
        self._responder = responder
        self.requests: list[ModelRequest] = []  # what it was asked, in order

    async def complete(self, request: ModelRequest) -> ModelReply:
        self.requests.append(request)
        return self._responder(request)

    @classmethod
    def answering(cls, answer: Any) -> FakeProvider:
        """Always the answer tool with ``answer``, or with ``answer(request)`` when it is a function."""

        def respond(request: ModelRequest) -> ModelReply:
            return tool_reply(answer(request) if callable(answer) else answer, request)

        return cls(respond)

    @classmethod
    def scripted(cls, *steps: ModelReply | Exception) -> FakeProvider:
        """These replies in order; an exception in the list is raised in its turn."""
        queue = list(steps)

        def respond(request: ModelRequest) -> ModelReply:
            if not queue:
                raise ProviderFailedError("FakeExhausted", "the scripted fake has no more replies")
            step = queue.pop(0)
            if isinstance(step, Exception):
                raise step
            return step

        return cls(respond)

    @classmethod
    def replaying(cls, cassette: Cassette) -> FakeProvider:
        def respond(request: ModelRequest) -> ModelReply:
            reply = cassette.get(request)
            if reply is None:
                raise ProviderFailedError(
                    "CassetteMiss", f"no recorded reply in {cassette.path.name}; record it again"
                )
            return reply

        return cls(respond)


class RecordingProvider:
    """A real provider whose every reply is also written to a cassette."""

    def __init__(self, inner: Provider, cassette: Cassette) -> None:
        self._inner = inner
        self.cassette = cassette

    @property
    def name(self) -> str:
        return self._inner.name

    @property
    def self_hosted(self) -> bool:
        return self._inner.self_hosted

    async def complete(self, request: ModelRequest) -> ModelReply:
        reply = await self._inner.complete(request)
        self.cassette.put(request, reply)
        return reply
