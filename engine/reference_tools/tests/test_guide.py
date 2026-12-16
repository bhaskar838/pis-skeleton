"""``engine/gate_tool`` is ``engine/README.md``'s example, byte for byte (P3-T10): the gate proves the guide, so the
two must not drift apart. Its manifest keeps to the contracts as ``dcs-tool validate`` checks them."""

from __future__ import annotations

import io
import re
from pathlib import Path

from dcs_tool_sdk import cli

ENGINE = Path(__file__).resolve().parents[2]
GATE = ENGINE / "gate_tool"
FILES = {
    "python": GATE / "acme_tools" / "membership_plans.py",
    "json": GATE / "manifest.json",
    "dockerfile": GATE / "Dockerfile",
}


def text(path: Path) -> str:
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def test_the_gate_tool_is_the_guides_example() -> None:
    found: dict[str, list[str]] = {}
    for lang, body in re.findall(r"```(\w+)\n(.*?)```", text(ENGINE / "README.md"), flags=re.S):
        found.setdefault(lang, []).append(body)
    for lang, path in FILES.items():
        assert found[lang] == [text(path)], f"{path.relative_to(ENGINE)} is not the guide's {lang} block"


def test_the_gate_tools_manifest_keeps_to_the_contracts() -> None:
    out = io.StringIO()
    assert cli.main(["validate", str(FILES["json"])], out) == 0, out.getvalue()
    assert "keeps to Tool Manifest v1" in out.getvalue()
