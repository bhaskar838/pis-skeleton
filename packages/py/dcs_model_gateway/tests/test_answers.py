"""Finding the answer in a model turn, and saying what is wrong with it."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from dcs_model_gateway import ModelReply, ModelRequest, Price
from dcs_model_gateway.answers import CUT_OFF, MAX_PROBLEM_CHARS, MAX_PROBLEMS, NO_ANSWER, check, extract
from dcs_model_gateway.types import repair_instruction

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["kind", "fields"],
    "properties": {
        "kind": {"enum": ["sales", "members"]},
        "fields": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["column", "confidence"],
                "properties": {"column": {"type": "string"}, "confidence": {"type": "number", "maximum": 1}},
            },
        },
    },
}
VALIDATOR = Draft202012Validator(SCHEMA)


def reply(tool_input: Any = None, text: str = "", stop: Any = "done") -> ModelReply:
    return ModelReply(tool_input=tool_input, text=text, stop=stop, tokens_in=10, tokens_out=5)


@pytest.mark.parametrize(
    ("turn", "expected"),
    [
        (reply({"kind": "sales"}), {"kind": "sales"}),
        (reply('{"kind": "sales"}'), {"kind": "sales"}),
        (reply("not json"), None),
        (reply(text='{"kind": "members"}'), {"kind": "members"}),
        (reply(text='Here you go:\n```json\n{"kind": "members"}\n```\nDone.'), {"kind": "members"}),
        (reply(text='Here you go:\n```\n{"kind": "members"}\n```'), {"kind": "members"}),
        (
            reply(text='The answer is {"kind": "sales", "fields": []} as asked.'),
            {"kind": "sales", "fields": []},
        ),
        (reply(text="I cannot help with that."), None),
        (reply(text="{ broken"), None),
        (reply(text=""), None),
    ],
)
def test_extract(turn: ModelReply, expected: Any) -> None:
    assert extract(turn) == expected


def test_a_fitting_answer_has_no_problems() -> None:
    value, problems = check(
        VALIDATOR, reply({"kind": "sales", "fields": [{"column": "Amt", "confidence": 0.9}]})
    )
    assert problems == ()
    assert value["kind"] == "sales"


def test_problems_name_the_path_and_the_rule() -> None:
    answer = {"kind": "rent", "fields": [{"column": "Amt", "confidence": 3}, {"confidence": 0.5}], "x": 1}
    value, problems = check(VALIDATOR, reply(answer))
    assert value == answer
    assert problems == (
        "(root): Additional properties are not allowed ('x' was unexpected)",
        "fields[0].confidence: 3 is greater than the maximum of 1",
        "fields[1]: 'column' is a required property",
        "kind: 'rent' is not one of ['sales', 'members']",
    )


def test_no_answer_and_a_cut_off_answer() -> None:
    assert check(VALIDATOR, reply(text="Sorry.")) == (None, (NO_ANSWER,))
    assert check(VALIDATOR, reply({"kind": "sales"}, stop="max_tokens")) == (None, (CUT_OFF,))


def test_problems_are_bounded() -> None:
    wide = Draft202012Validator(
        {"type": "object", "additionalProperties": {"type": "integer", "maxLength": 1}}
    )
    answer = {f"k{i:02d}" + "x" * 300: "text" for i in range(30)}
    _, problems = check(wide, reply(answer))
    assert len(problems) == MAX_PROBLEMS
    assert all(len(p) <= MAX_PROBLEM_CHARS for p in problems)


def test_cost_is_the_price_per_million_times_the_tokens() -> None:
    glm5_mumbai = Price(Decimal("1.20"), Decimal("3.84"))
    assert glm5_mumbai.cost_micros(6_000, 1_000) == 11_040  # $0.01104
    assert glm5_mumbai.cost_micros(0, 0) == 0
    deepseek_london = Price(Decimal("0.961"), Decimal("2.8675"))
    assert deepseek_london.cost_micros(1, 1) == 4  # 3.8285, half up
    assert Price(Decimal("0.5"), Decimal(0)).cost_micros(1, 0) == 1
    assert Price(Decimal("0.5"), Decimal(0)).cost_micros(3, 0) == 2


def test_the_repair_instruction_lists_the_problems() -> None:
    from dcs_model_gateway.types import Repair

    base = ModelRequest("m", "r", "s", "u", "d", {"type": "object"}, 10, 0.0)
    with pytest.raises(ValueError, match="not a repair request"):
        repair_instruction(base)
    note = repair_instruction(
        ModelRequest("m", "r", "s", "u", "d", {"type": "object"}, 10, 0.0, Repair(reply(), ("a: x", "b: y")))
    )
    assert note == (
        "That answer does not fit the required schema:\n- a: x\n- b: y\n"
        "Call the answer tool again with a complete, corrected answer."
    )
