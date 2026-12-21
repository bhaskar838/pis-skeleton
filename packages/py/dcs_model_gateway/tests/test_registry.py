"""Prompt files: the shipped ones load, and a malformed one never does."""

from __future__ import annotations

import hashlib
import textwrap
from pathlib import Path
from typing import Any

import pytest
import yaml

from dcs_model_gateway import PromptError, PromptRegistry, builtin
from dcs_model_gateway.registry import parse

GOOD: dict[str, Any] = {
    "task": "classify",
    "version": 2,
    "description": "Pick a table kind.",
    "max_output_tokens": 512,
    "temperature": 0,
    "inputs": ["columns", "hint"],
    "system": "You classify tables. Costs are in $$.",
    "user": "Columns: ${columns}\nHint: $hint",
    "schema": {"type": "object", "required": ["kind"], "properties": {"kind": {"type": "string"}}},
}


def text(doc: dict[str, Any]) -> str:
    return yaml.safe_dump(doc, sort_keys=False)


def broken(**changes: Any) -> str:
    doc = dict(GOOD)
    for key, value in changes.items():
        if value is ...:
            doc.pop(key)
        else:
            doc[key] = value
    return text(doc)


def test_the_shipped_prompts_load() -> None:
    registry = builtin()
    assert "ping" in registry.tasks()
    ping = registry.get("ping")
    assert (ping.id, ping.inputs, ping.max_output_tokens, ping.temperature) == (
        "ping@v1",
        ("word",),
        256,
        0.0,
    )
    assert registry.get("ping", 1) is ping


def test_a_good_file_parses_and_renders() -> None:
    prompt = parse("classify@v2.yaml", text(GOOD))
    assert prompt.id == "classify@v2"
    system, user = prompt.render({"columns": "a, b", "hint": "sales"})
    assert system == "You classify tables. Costs are in $."
    assert user == "Columns: a, b\nHint: sales"
    assert list(prompt.validator.iter_errors({"kind": 1}))


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"columns": "a"}, "missing inputs ['hint']"),
        ({"columns": "a", "hint": "b", "other": "c"}, "unknown inputs ['other']"),
        ({"columns": "a", "hint": 3}, "every input must be text"),
    ],
)
def test_render_takes_exactly_the_declared_inputs(values: dict[str, Any], message: str) -> None:
    prompt = parse("classify@v2.yaml", text(GOOD))
    with pytest.raises(PromptError, match=message.replace("[", r"\[").replace("]", r"\]")):
        prompt.render(values)


@pytest.mark.parametrize(
    ("name", "body", "message"),
    [
        ("classify.yaml", text(GOOD), "named <task>@v<N>.yaml"),
        ("Classify@v2.yaml", text(GOOD), "named <task>@v<N>.yaml"),
        ("classify@v0.yaml", text(GOOD), "named <task>@v<N>.yaml"),
        ("classify@v2.yaml", "a: [", "not YAML"),
        ("classify@v2.yaml", "- a list", "needs exactly the keys"),
        ("classify@v2.yaml", broken(extra="x"), "needs exactly the keys"),
        ("classify@v2.yaml", broken(schema=...), "needs exactly the keys"),
        ("classify@v3.yaml", text(GOOD), "must match the file name"),
        ("other@v2.yaml", text(GOOD), "must match the file name"),
        ("classify@v2.yaml", broken(description="  "), "description must be text"),
        ("classify@v2.yaml", broken(user=7), "user must be text"),
        ("classify@v2.yaml", broken(inputs="columns"), "inputs must be a list"),
        ("classify@v2.yaml", broken(inputs=["columns", "columns", "hint"]), "inputs must be a list"),
        ("classify@v2.yaml", broken(system="Price: $5"), "stray"),
        ("classify@v2.yaml", broken(inputs=["columns"]), "the templates use"),
        ("classify@v2.yaml", broken(inputs=["columns", "hint", "spare"]), "the templates use"),
        ("classify@v2.yaml", broken(max_output_tokens=0), "max_output_tokens"),
        ("classify@v2.yaml", broken(max_output_tokens=True), "max_output_tokens"),
        ("classify@v2.yaml", broken(max_output_tokens=40_000), "max_output_tokens"),
        ("classify@v2.yaml", broken(temperature=1.5), "temperature"),
        ("classify@v2.yaml", broken(temperature=False), "temperature"),
        ("classify@v2.yaml", broken(schema={"type": "array"}), "must describe an object"),
        ("classify@v2.yaml", broken(schema=["object"]), "must describe an object"),
        ("classify@v2.yaml", broken(schema={"type": "object", "required": 3}), "not a valid JSON Schema"),
    ],
)
def test_a_malformed_file_is_refused(name: str, body: str, message: str) -> None:
    with pytest.raises(PromptError, match=message.replace("<", ".").replace(">", ".")):
        parse(name, body)


def test_lookups(tmp_path: Path) -> None:
    (tmp_path / "classify@v1.yaml").write_text(text(GOOD | {"version": 1}), encoding="utf-8")
    (tmp_path / "classify@v2.yaml").write_text(text(GOOD), encoding="utf-8")
    (tmp_path / "README.md").write_text("not a prompt", encoding="utf-8")
    registry = PromptRegistry.load(tmp_path)
    assert registry.tasks() == ["classify"]
    assert registry.get("classify").version == 2
    assert registry.get("classify", 1).version == 1
    with pytest.raises(PromptError, match="no prompt for task 'ping'"):
        registry.get("ping")
    with pytest.raises(PromptError, match="no prompt classify@v3"):
        registry.get("classify", 3)


def test_a_version_is_declared_once() -> None:
    prompt = parse("classify@v2.yaml", text(GOOD))
    with pytest.raises(PromptError, match="declared twice"):
        PromptRegistry([prompt, prompt])


def test_a_released_prompt_does_not_change() -> None:
    """``llm_call.prompt_version`` names the text that was sent, so a shipped prompt file is frozen. A new wording
    is a new file; this test lists each file's hash, and only a new entry may be added."""
    folder = Path(__file__).parents[1] / "src" / "dcs_model_gateway" / "prompts"
    hashes = {
        f.name: hashlib.sha256(f.read_bytes().replace(b"\r\n", b"\n")).hexdigest()[:16]
        for f in sorted(folder.glob("*.yaml"))
    }
    assert hashes == RELEASED, textwrap.dedent(
        """
        A shipped prompt changed or a new one is not listed. Never edit a released prompt: copy it to the next
        version. Add the new file's hash here.
        """
    )


RELEASED = {
    "map_fields@v1.yaml": "73a0b2966d7dc5a8",
    "map_fields@v2.yaml": "4505f97e76404f4e",
    "map_fields@v3.yaml": "28ddd80f6b6eaf23",
    "map_fields@v4.yaml": "73ef29ed30fc6299",
    "normalise_tool@v1.yaml": "0042c9f49e765987",
    "ping@v1.yaml": "7c24e7c057aa7f3f",
}
