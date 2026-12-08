"""The prompt registry: versioned prompt files in the package, ``prompts/<task>@v<N>.yaml`` (plan D3).

A prompt file holds the system and user templates, the inputs they take, the JSON Schema of the answer and the
answer's token budget. A released file never changes: a new wording is a new version, so every ``llm_call`` row
names exactly the text that was sent. Files are checked when they load:

- the name matches the ``task`` and ``version`` inside;
- the templates use exactly the declared ``inputs`` (``${name}``, nothing else);
- the schema is a valid JSON Schema (2020-12) of an object, the shape of a tool's input.

Templates are filled with :class:`string.Template`, never evaluated.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from importlib import resources
from importlib.resources.abc import Traversable
from string import Template
from typing import Any

import yaml
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from dcs_model_gateway.errors import PromptError

_FILE = re.compile(r"^(?P<task>[a-z][a-z0-9_]{0,40})@v(?P<version>[1-9][0-9]{0,3})\.yaml$")
_KEYS = {
    "task",
    "version",
    "description",
    "max_output_tokens",
    "temperature",
    "inputs",
    "system",
    "user",
    "schema",
}
MAX_OUTPUT_TOKENS = 32_000


@dataclass(frozen=True)
class Prompt:
    task: str
    version: int
    description: str
    system: str
    user: str
    inputs: tuple[str, ...]
    schema: Mapping[str, Any]
    max_output_tokens: int
    temperature: float
    validator: Draft202012Validator = field(compare=False, repr=False)

    @property
    def id(self) -> str:
        return f"{self.task}@v{self.version}"

    def render(self, values: Mapping[str, str]) -> tuple[str, str]:
        """The system and user text with ``values`` filled in. The values must be exactly the declared inputs."""
        missing = sorted(set(self.inputs) - set(values))
        extra = sorted(set(values) - set(self.inputs))
        if missing or extra:
            raise PromptError(f"{self.id}: missing inputs {missing}, unknown inputs {extra}")
        if not all(isinstance(v, str) for v in values.values()):
            raise PromptError(f"{self.id}: every input must be text")
        return Template(self.system).substitute(values), Template(self.user).substitute(values)


def parse(name: str, text: str) -> Prompt:
    """One prompt file, checked."""
    match = _FILE.match(name)
    if match is None:
        raise PromptError(f"{name}: a prompt file is named <task>@v<N>.yaml")
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise PromptError(f"{name}: not YAML ({type(exc).__name__})") from None
    if not isinstance(doc, dict) or set(doc) != _KEYS:
        raise PromptError(f"{name}: needs exactly the keys {sorted(_KEYS)}")
    if doc["task"] != match["task"] or doc["version"] != int(match["version"]):
        raise PromptError(f"{name}: task and version must match the file name")
    for key in ("description", "system", "user"):
        if not isinstance(doc[key], str) or not doc[key].strip():
            raise PromptError(f"{name}: {key} must be text")
    inputs = doc["inputs"]
    if (
        not isinstance(inputs, list)
        or not all(isinstance(i, str) for i in inputs)
        or len(set(inputs)) != len(inputs)
    ):
        raise PromptError(f"{name}: inputs must be a list of distinct names")
    used: set[str] = set()
    for key in ("system", "user"):
        template = Template(doc[key])
        if not template.is_valid():
            raise PromptError(f"{name}: {key} has a stray '$' (write '$$' for a dollar sign)")
        used |= set(template.get_identifiers())
    if used != set(inputs):
        raise PromptError(f"{name}: the templates use {sorted(used)} but the inputs are {sorted(inputs)}")
    tokens = doc["max_output_tokens"]
    if isinstance(tokens, bool) or not isinstance(tokens, int) or not 1 <= tokens <= MAX_OUTPUT_TOKENS:
        raise PromptError(f"{name}: max_output_tokens must be 1 to {MAX_OUTPUT_TOKENS}")
    temperature = doc["temperature"]
    if isinstance(temperature, bool) or not isinstance(temperature, int | float) or not 0 <= temperature <= 1:
        raise PromptError(f"{name}: temperature must be between 0 and 1")
    schema = doc["schema"]
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise PromptError(f"{name}: the schema must describe an object (a tool's input)")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise PromptError(f"{name}: not a valid JSON Schema ({exc.message})") from None
    return Prompt(
        task=doc["task"],
        version=doc["version"],
        description=doc["description"].strip(),
        system=doc["system"],
        user=doc["user"],
        inputs=tuple(inputs),
        schema=schema,
        max_output_tokens=tokens,
        temperature=float(temperature),
        validator=Draft202012Validator(schema),
    )


class PromptRegistry:
    def __init__(self, prompts: Iterable[Prompt]) -> None:
        self._by_id: dict[tuple[str, int], Prompt] = {}
        for p in prompts:
            if (p.task, p.version) in self._by_id:
                raise PromptError(f"{p.id} is declared twice")
            self._by_id[(p.task, p.version)] = p

    @classmethod
    def load(cls, folder: Traversable) -> PromptRegistry:
        return cls(
            parse(f.name, f.read_text(encoding="utf-8")) for f in folder.iterdir() if f.name.endswith(".yaml")
        )

    def tasks(self) -> list[str]:
        return sorted({task for task, _ in self._by_id})

    def get(self, task: str, version: int | None = None) -> Prompt:
        if version is None:
            versions = [v for t, v in self._by_id if t == task]
            if not versions:
                raise PromptError(f"no prompt for task {task!r}")
            version = max(versions)
        try:
            return self._by_id[(task, version)]
        except KeyError:
            raise PromptError(f"no prompt {task}@v{version}") from None


@functools.cache
def builtin() -> PromptRegistry:
    """The prompts shipped in this package."""
    return PromptRegistry.load(resources.files("dcs_model_gateway") / "prompts")
