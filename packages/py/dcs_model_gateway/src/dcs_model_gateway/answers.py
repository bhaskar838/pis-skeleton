"""From a model turn to a checked answer.

The models on Bedrock that F2 allows have no guaranteed JSON mode, so the answer is asked for as a call to the
``answer`` tool, whose input schema is the task's schema, and checked here whatever the model did:

1. the answer tool's input, if the model called it (a JSON string is parsed);
2. otherwise JSON in the text: the whole text, a fenced block, or the outermost ``{...}``.

The answer is then validated against the schema. Problems name a JSON path and the rule broken; they go back to the
model in the repair turn and are never logged.
"""

from __future__ import annotations

import json
import re
from typing import Any

from jsonschema import Draft202012Validator

from dcs_model_gateway.types import ModelReply

MAX_PROBLEMS = 20
MAX_PROBLEM_CHARS = 200
_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)
NO_ANSWER = "(root): no answer: call the answer tool with the answer as its input"
CUT_OFF = "(root): the answer was cut off at the token limit; answer more briefly"


def _json(text: str) -> Any:
    candidates = [text.strip(), *(m.strip() for m in _FENCE.findall(text))]
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        if not candidate:
            continue
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    return None


def extract(reply: ModelReply) -> Any:
    """The answer the model gave, or None."""
    if reply.tool_input is not None:
        if isinstance(reply.tool_input, str):
            return _json(reply.tool_input)
        return reply.tool_input
    return _json(reply.text)


def _path(parts: Any) -> str:
    out = "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in parts)
    return out.lstrip(".") or "(root)"


def check(validator: Draft202012Validator, reply: ModelReply) -> tuple[Any, tuple[str, ...]]:
    """The answer and what is wrong with it (nothing, when it fits)."""
    if reply.stop == "max_tokens":
        return None, (CUT_OFF,)
    value = extract(reply)
    if value is None:
        return None, (NO_ANSWER,)
    errors = sorted(validator.iter_errors(value), key=lambda e: (list(map(str, e.absolute_path)), e.message))
    problems = tuple(
        f"{_path(e.absolute_path)}: {e.message}"[:MAX_PROBLEM_CHARS] for e in errors[:MAX_PROBLEMS]
    )
    return value, problems
