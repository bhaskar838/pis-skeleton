"""No LLM on the transform or data path (Phase 2 plan D4, ADR-0044), and no LLM client outside the Model Gateway (D3,
ADR-0048).

``lint-imports`` forbids the Model Gateway and the LLM SDKs in the packages named by the pyproject contract. Bedrock's
runtime is reached through boto3, which those packages may import for S3 and KMS, and an OpenAI-compatible endpoint
through httpx (ADR-0056), so the import graph cannot see either; this test looks for the Bedrock client's service name
and the Chat Completions path in the same packages' source instead.
"""

from __future__ import annotations

import importlib.util
import re
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = "No LLM on the transform or data path (D4)"
GATEWAY_CONTRACT = "Only the mapping worker uses the Model Gateway (D3)"
# May import the gateway: the gateway itself and the mapping worker (P2-T6a). The D4 contract covers the rest.
GATEWAY_USERS = {"dcs_model_gateway", "mapping_worker"}
BEDROCK_RUNTIME = re.compile(
    r"bedrock[-_](agent[-_])?runtime|bedrock[-_]mantle|chat/completions", re.IGNORECASE
)


def _config() -> dict[str, Any]:
    config: dict[str, Any] = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"][
        "importlinter"
    ]
    return config


def _sources() -> list[str]:
    (contract,) = [c for c in _config()["contracts"] if c["name"] == CONTRACT]
    assert {"dcs_model_gateway", "anthropic", "openai"} <= set(contract["forbidden_modules"])
    return list(contract["source_modules"])


def _package_dir(name: str) -> Path:
    spec = importlib.util.find_spec(name)
    assert spec is not None and spec.submodule_search_locations, name
    return Path(next(iter(spec.submodule_search_locations)))


def test_the_contract_covers_the_execution_path() -> None:
    assert {"dcs_dsl", "dcs_transform", "transform_worker", "data_api"} <= set(_sources())


def _clients(packages: list[str]) -> list[str]:
    found = []
    for name in packages:
        files = sorted(_package_dir(name).rglob("*.py"))
        assert files, name
        for path in files:
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if BEDROCK_RUNTIME.search(line):
                    found.append(f"{path.relative_to(ROOT)}:{number}")
    return found


def test_no_bedrock_runtime_client_on_the_execution_path() -> None:
    found = _clients(_sources())
    assert not found, f"an LLM client on the transform or data path (D4): {found}"


def test_the_gateway_contract_covers_every_other_package() -> None:
    config = _config()
    (contract,) = [c for c in config["contracts"] if c["name"] == GATEWAY_CONTRACT]
    assert contract["forbidden_modules"] == ["dcs_model_gateway"]
    others = set(config["root_packages"]) - GATEWAY_USERS - set(_sources())
    assert others <= set(contract["source_modules"]), others - set(contract["source_modules"])


def test_only_the_gateway_has_a_bedrock_runtime_client() -> None:
    others = [name for name in _config()["root_packages"] if name not in GATEWAY_USERS]
    found = _clients(others)
    assert not found, f"an LLM client outside the Model Gateway (D3): {found}"
    assert _clients(["dcs_model_gateway"]), "the pattern no longer finds the gateway's own client"


def test_the_pattern_finds_the_clients() -> None:
    clients = (
        'boto3.client("bedrock-runtime")',
        "session.client('bedrock_runtime')",
        '"bedrock-agent-runtime"',
        "https://bedrock-mantle.us-east-1.api.aws",
        'base_url.rstrip("/") + "/chat/completions"',
    )
    for line in clients:
        assert BEDROCK_RUNTIME.search(line), line
    assert not BEDROCK_RUNTIME.search('boto3.client("kms")')
