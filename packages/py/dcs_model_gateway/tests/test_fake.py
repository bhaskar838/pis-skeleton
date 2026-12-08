"""The fake provider and its cassettes: deterministic, offline, and faithful to what was recorded."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from dcs_model_gateway import ModelReply, ModelRequest, ProviderFailedError, ProviderUnavailableError
from dcs_model_gateway.providers import Cassette, FakeProvider, RecordingProvider
from dcs_model_gateway.providers.fake import estimate_tokens, fingerprint, text_reply, tool_reply
from dcs_model_gateway.types import Repair

REQUEST = ModelRequest(
    model="zai.glm-5",
    region="ap-south-1",
    system="You answer.",
    user="Say ok.",
    tool_description="Answer.",
    schema={"type": "object"},
    max_output_tokens=100,
    temperature=0.0,
)


async def test_answering_with_a_value_or_a_function() -> None:
    fixed = FakeProvider.answering({"status": "ok"})
    reply = await fixed.complete(REQUEST)
    assert (reply.tool_input, reply.stop, reply.text) == ({"status": "ok"}, "done", "")
    assert reply.tokens_in == estimate_tokens(REQUEST.system + REQUEST.user)
    assert fixed.requests == [REQUEST]
    echo = FakeProvider.answering(lambda request: {"echo": request.user})
    assert (await echo.complete(REQUEST)).tool_input == {"echo": "Say ok."}
    assert (fixed.name, fixed.self_hosted) == ("fake", False)


async def test_scripted_replies_and_errors_in_order() -> None:
    fake = FakeProvider.scripted(
        text_reply("hmm"), ProviderUnavailableError("ThrottlingException", "slow down")
    )
    assert (await fake.complete(REQUEST)).text == "hmm"
    with pytest.raises(ProviderUnavailableError):
        await fake.complete(REQUEST)
    with pytest.raises(ProviderFailedError, match="FakeExhausted"):
        await fake.complete(REQUEST)


def test_reply_helpers() -> None:
    assert tool_reply({"a": 1}).tokens_in == 1
    assert tool_reply({"a": 1}, tokens_out=9).tokens_out == 9
    cut = text_reply("x" * 40, stop="max_tokens", tokens_in=7)
    assert (cut.stop, cut.tokens_in, cut.tokens_out) == ("max_tokens", 7, 10)


def test_the_fingerprint_ignores_the_region_only() -> None:
    same = fingerprint(REQUEST)
    assert fingerprint(dataclasses.replace(REQUEST, region="eu-west-2")) == same
    for change in ({"model": "deepseek.v3.2"}, {"user": "Say no."}, {"temperature": 0.5}, {"schema": {}}):
        assert fingerprint(dataclasses.replace(REQUEST, **change)) != same  # type: ignore[arg-type]
    repaired = dataclasses.replace(REQUEST, repair=Repair(text_reply("no"), ("(root): no answer",)))
    assert fingerprint(repaired) != same
    other_problem = dataclasses.replace(REQUEST, repair=Repair(text_reply("no"), ("kind: wrong",)))
    assert fingerprint(other_problem) != fingerprint(repaired)


async def test_record_then_replay(tmp_path: Path) -> None:
    path = tmp_path / "ping.json"
    real = FakeProvider.scripted(tool_reply({"status": "ok"}, tokens_out=3), text_reply("prose"))
    recorder = RecordingProvider(real, Cassette(path))
    assert (recorder.name, recorder.self_hosted) == ("fake", False)
    first = await recorder.complete(REQUEST)
    repair = dataclasses.replace(REQUEST, repair=Repair(first, ("x: y",)))
    second = await recorder.complete(repair)

    stored = json.loads(path.read_text(encoding="utf-8"))
    assert set(stored) == {fingerprint(REQUEST), fingerprint(repair)}
    assert "Say ok." not in path.read_text(encoding="utf-8")  # only hashes of what was sent
    assert path.read_bytes().endswith(b"}\n")

    replay = FakeProvider.replaying(Cassette(path))
    assert await replay.complete(REQUEST) == first
    assert await replay.complete(repair) == second
    with pytest.raises(ProviderFailedError, match="CassetteMiss"):
        await replay.complete(dataclasses.replace(REQUEST, user="Something new."))


def test_a_reply_keeps_its_provider_turn_out_of_equality() -> None:
    a = ModelReply({"k": 1}, "", "done", 1, 1, turn={"content": [1]})
    b = ModelReply({"k": 1}, "", "done", 1, 1, turn=None)
    assert a == b
    assert "turn" not in repr(a)
