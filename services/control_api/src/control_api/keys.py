"""The key service a process opens tenant keys with: local files in dev and CI, AWS KMS in staging and production.

A module of its own so a worker can build one without the API's state (``control_api.state`` imports the app's
whole graph, tenant connections included).
"""

from __future__ import annotations

import base64
from pathlib import Path

from control_api.settings import ControlSettings
from dcs_vault import AwsKmsKeyService, KeyService, LocalKeyService


def build_key_service(settings: ControlSettings) -> KeyService:
    if settings.key_service == "aws":
        return AwsKmsKeyService.from_region(settings.aws_region)
    raw = settings.local_master_key.get_secret_value()
    if not raw:
        raise RuntimeError("DCS_LOCAL_MASTER_KEY is required when DCS_KEY_SERVICE=local")
    return LocalKeyService(base64.b64decode(raw), Path(settings.local_key_dir))
