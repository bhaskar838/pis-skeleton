"""The Bridge relay's defaults, written from the control panel's catalog (ADR-0011, ADR-0159).

The relay is a Go program and reads the panel's values from ``platform_setting``, which holds only what an operator has
changed. What it uses otherwise is written here from the one catalog; ``test_bridge_unit.py`` fails when the file is not
current. ``make codegen`` runs it.
"""

from __future__ import annotations

import json
from pathlib import Path

from control_api.config.catalog import SETTINGS_BY_KEY

PATH = Path(__file__).parents[1] / "services/bridge_relay/internal/settings/defaults.json"
PREFIX = "wheels.bridge_"


def text() -> str:
    defaults = {
        key: setting.default for key, setting in sorted(SETTINGS_BY_KEY.items()) if key.startswith(PREFIX)
    }
    return json.dumps(defaults, indent=2) + "\n"


if __name__ == "__main__":
    PATH.write_text(text(), encoding="utf-8", newline="\n")
