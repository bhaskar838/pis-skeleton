"""Writes ``docs/research/connector_coverage.md`` from ``catalog/seed/`` (ADR-0128), so the two never disagree.

``--check`` writes nothing and fails when the document is not what the seeds make (``test_catalog.py`` checks the
same). Every seed is checked against ``catalog/schema.json`` first; a seed that does not keep to it stops here, as it
would stop a deploy.
"""

from __future__ import annotations

import sys
from pathlib import Path

from control_api.catalog import CatalogError, read, render_coverage

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "research" / "connector_coverage.md"


def main(argv: list[str]) -> int:
    try:
        text = render_coverage(read(ROOT / "catalog"))
    except CatalogError as exc:
        print(exc, file=sys.stderr)
        return 1
    if "--check" in argv:
        if not OUT.exists() or OUT.read_text(encoding="utf-8") != text:
            print(
                f"{OUT.relative_to(ROOT)} is stale: run python scripts/catalog_coverage.py", file=sys.stderr
            )
            return 1
        return 0
    OUT.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
