"""The reference tools (SPEC §7.7, plan D12): the "test motor" that proves the socket works, built on the Tool SDK
as an engine team's tool would be. Each is a module with one ``@run`` handler and a manifest in ``manifests/``,
``<tool id>.json``; ``Dockerfile`` builds one image per tool on the tool base image (ADR-0083).

They are deliberately trivial. Real analytics belong to the Intelligence Engine, not here (§0, docs/ENGINE_BACKLOG.md).
"""

from __future__ import annotations

import json
from pathlib import Path

from dcs_contracts.tool_manifest import ToolManifest, validate_tool_manifest

MANIFESTS = Path(__file__).parent / "manifests"


def manifest(tool_id: str) -> ToolManifest:
    """The manifest of reference tool ``tool_id`` (``ref.echo``), checked against the contract."""
    return validate_tool_manifest(json.loads((MANIFESTS / f"{tool_id}.json").read_text(encoding="utf-8")))


def tool_ids() -> list[str]:
    return sorted(path.stem for path in MANIFESTS.glob("ref.*.json"))


def module_of(tool_id: str) -> str:
    """The module that holds the tool's handler: ``ref.echo`` is ``ref_tools.echo``."""
    return "ref_tools." + tool_id.split(".", 1)[1]
