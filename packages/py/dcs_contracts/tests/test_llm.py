"""The LLM call types shared by the Model Gateway and control-api (ADR-0048): the tuples list exactly the literal
values, and a metered call is an immutable record without any text from the prompt or the answer."""

from __future__ import annotations

import dataclasses
import uuid
from typing import get_args

import pytest

from dcs_contracts.llm import LLM_CALL_STATUSES, LLM_MODES, LlmCall, LlmCallStatus, LlmMode


def test_the_vocabularies_match_their_types() -> None:
    assert LLM_MODES == get_args(LlmMode) == ("masked", "off", "self_hosted_only")
    assert LLM_CALL_STATUSES == get_args(LlmCallStatus) == ("ok", "invalid", "refused", "error")


def test_a_metered_call_is_a_frozen_record_of_counts() -> None:
    call = LlmCall(uuid.uuid4(), "ping", "ping@v1", "fake", "zai.glm-5", "ap-south-1", 1, "ok", 10, 2, 20, 5)
    assert (call.dataset_id, call.error) == (None, None)
    with pytest.raises(dataclasses.FrozenInstanceError):
        call.status = "error"  # type: ignore[misc]
    fields = {f.name for f in dataclasses.fields(LlmCall)}
    assert not fields & {"prompt", "inputs", "answer", "text", "message"}
