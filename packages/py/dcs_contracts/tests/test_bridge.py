"""Bridge Protocol v1 in Python (P5-T3a, ADR-0157): the generated code reads the bytes Go writes as the same messages.
Which messages are valid is Go's to say (``packages/go/bridge_protocol``), from the same examples."""

from __future__ import annotations

import base64
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from google.protobuf import json_format
from google.protobuf.message import Message
from google.protobuf.unknown_fields import UnknownFieldSet

from dcs_contracts.bridge.v1 import bridge_pb2 as pb

ROOT = Path(__file__).resolve().parents[4]
EXAMPLES: list[dict[str, Any]] = json.loads(
    (ROOT / "contracts" / "examples" / "bridge" / "messages.json").read_text(encoding="utf-8")
)
VALID = [e for e in EXAMPLES if "breaks" not in e]


def message(name: str) -> Message:
    built: Message = getattr(pb, name)()
    return built


@pytest.mark.parametrize("example", VALID, ids=lambda e: e["name"])
def test_python_reads_what_go_writes(example: dict[str, Any]) -> None:
    wanted = json_format.ParseDict(example["json"], message(example["message"]))
    read = message(example["message"])
    read.ParseFromString(base64.b64decode(example["wire"]))
    assert read == wanted
    assert len(UnknownFieldSet(read)) == 0
    again = message(example["message"])
    again.ParseFromString(read.SerializeToString())
    assert again == wanted


def test_the_examples_hold_every_message_the_stream_carries() -> None:
    sent = {
        (e["message"], json_format.ParseDict(e["json"], message(e["message"])).WhichOneof("message"))
        for e in VALID
        if e["message"] in ("ConnectRequest", "ConnectResponse")
    }
    for name in ("ConnectRequest", "ConnectResponse"):
        kinds = {f.name for f in getattr(pb, name).DESCRIPTOR.oneofs_by_name["message"].fields}
        assert kinds - {kind for m, kind in sent if m == name} <= {"inventory", "policy", "certificate"}


def test_the_other_contracts_load_without_protobuf() -> None:
    """Tool images carry the contracts but not protobuf: only ``dcs_contracts.bridge.v1`` may need it."""
    code = (
        "import sys; sys.modules['google.protobuf'] = None\n"
        "import dcs_contracts, dcs_contracts.bridge, dcs_contracts.workflows, dcs_contracts.contract_test\n"
        "import dcs_contracts.tool_run_request, dcs_contracts.manifest, dcs_contracts.connector_spec"
    )
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)  # noqa: S603 - our own interpreter
