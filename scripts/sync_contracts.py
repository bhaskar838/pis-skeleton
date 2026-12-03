"""Copy every contract in ``contracts/`` into ``dcs_contracts`` (``make codegen``).

Installed packages cannot read the repository's ``contracts/`` directory, so the package ships byte-identical copies.
``packages/py/dcs_contracts/tests/test_manifest.py`` fails when a copy is stale.
"""

from __future__ import annotations

import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "contracts"
TARGET = ROOT / "packages" / "py" / "dcs_contracts" / "src" / "dcs_contracts" / "schemas"


def main() -> None:
    TARGET.mkdir(parents=True, exist_ok=True)
    for path in sorted(SOURCE.glob("*.json")):
        shutil.copyfile(path, TARGET / path.name)
        print(f"copied {path.name}")


if __name__ == "__main__":
    main()
