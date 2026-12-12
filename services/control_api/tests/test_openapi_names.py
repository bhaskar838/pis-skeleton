"""The OpenAPI schema names are the models' own (P3-T8a1). Two models with one name in one app get module-qualified
names (``control_api__tool_runs__RunOut``), which silently renames the TS client's types: name models apart."""

from __future__ import annotations

import base64
import os
from pathlib import Path

from pydantic import SecretStr


def test_no_schema_name_is_module_qualified(tmp_path: Path) -> None:
    from control_api.main import create_app
    from control_api.settings import ControlSettings

    key = base64.b64encode(os.urandom(32)).decode()
    app = create_app(ControlSettings(local_master_key=SecretStr(key), local_key_dir=str(tmp_path)))
    names = app.openapi()["components"]["schemas"]
    assert [name for name in names if "__" in name] == []
