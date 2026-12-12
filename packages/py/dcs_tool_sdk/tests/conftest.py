"""A sandbox for the SPEC's example tool (``contracts/examples``), allowed to emit any block type."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from dcs_contracts.tool_manifest import block_types
from dcs_tool_sdk.testing import Sandbox

ROOT = Path(__file__).resolve().parents[4]


def example(name: str) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads((ROOT / "contracts" / "examples" / name).read_text(encoding="utf-8"))
    return doc


@pytest.fixture
def manifest() -> dict[str, Any]:
    return example("tool_manifest.v1.json")


@pytest.fixture
def sandbox(tmp_path: Path) -> Sandbox:
    manifest = example("tool_manifest.v1.json")
    manifest["outputs"] = list(block_types())
    return Sandbox(
        tmp_path, manifest, example("tool_run_request.v1.json"), {"drp_version": "1.0", "entities": {}}
    )
