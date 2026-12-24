"""Pairing codes' own rules, without a database (P5-T3b, ADR-0158): the alphabet is the contract's, what Postgres keeps
is the HMAC the relay computes, a deployment without a key pairs nothing, and an agent is online while it is heard."""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from pydantic import SecretStr, ValidationError

from control_api import bridge
from control_api.config.catalog import SETTINGS_BY_KEY
from control_api.models import BridgeAgent
from control_api.settings import ControlSettings
from control_api.state import AppState
from dcs_common.problem import ProblemError

ROOT = Path(__file__).resolve().parents[3]
CONTRACTS = ROOT / "contracts"
RELAY = ROOT / "services" / "bridge_relay"


def test_a_code_is_what_the_contract_reads() -> None:
    proto = (CONTRACTS / "bridge" / "v1" / "bridge.proto").read_text(encoding="utf-8")
    found = re.search(r'string pairing_code = 1 \[.*pattern = "([^"]+)"', proto)
    assert found is not None
    rule = re.compile(found.group(1))
    codes = {bridge.new_code() for _ in range(200)}
    assert len(codes) == 200 and all(rule.fullmatch(c) for c in codes)
    allowed = {chr(c) for c in range(33, 127) if rule.fullmatch(chr(c) * bridge.CODE_LENGTH)}
    assert allowed == set(bridge.CODE_ALPHABET)  # every character the contract takes is used, and no other


def test_the_stored_hmac_is_the_one_the_relay_computes() -> None:
    doc = json.loads((CONTRACTS / "examples" / "bridge" / "pairing.json").read_text(encoding="utf-8"))
    assert doc["prefix"].encode() == bridge.CODE_INFO
    for case in doc["codes"]:
        assert bridge.code_hmac(doc["key"].encode(), case["code"]).hex() == case["hmac_sha256"]


def test_the_relays_defaults_are_the_catalogs() -> None:
    """Run ``python scripts/bridge_settings.py`` after changing a ``wheels.bridge_`` setting's default."""
    written = json.loads((RELAY / "internal" / "settings" / "defaults.json").read_text(encoding="utf-8"))
    declared = {k: d.default for k, d in SETTINGS_BY_KEY.items() if k.startswith("wheels.bridge_")}
    assert written == json.loads(json.dumps(declared))


def test_a_deployment_without_a_key_pairs_nothing() -> None:
    state = cast(AppState, SimpleNamespace(settings=SimpleNamespace(bridge_pairing_key=SecretStr(""))))
    with pytest.raises(ProblemError) as caught:
        bridge.pairing_key(state)
    assert (caught.value.status, caught.value.slug) == (503, "bridge-unavailable")


def test_a_short_key_is_refused() -> None:
    with pytest.raises(ValidationError, match="bridge_pairing_key must be at least 32 characters"):
        ControlSettings(bridge_pairing_key=SecretStr("short"))


def test_an_agent_is_online_while_it_is_heard() -> None:
    now, after = datetime.now(UTC), timedelta(minutes=3)
    heard = BridgeAgent(status="active", last_seen_at=now - timedelta(minutes=2))
    silent = BridgeAgent(status="active", last_seen_at=now - timedelta(minutes=4))
    revoked = BridgeAgent(status="revoked", last_seen_at=now)
    after = timedelta(minutes=3)
    assert [bridge.away(a, after, now) for a in (heard, silent)] == [None, "agent_offline"]
    held = BridgeAgent(status="active", last_seen_at=now, paused=True)
    assert bridge.away(held, after, now) == "agent_paused"
    assert [bridge.is_online(a, after, now) for a in (heard, silent, revoked)] == [True, False, False]


def test_an_agent_is_overdue_once_people_would_be_told() -> None:
    now = datetime.now(UTC)

    def out(gone: timedelta) -> tuple[bool, bool]:
        agent = BridgeAgent(
            id=uuid.uuid4(),
            hostname="ACCOUNTS-PC",
            os="windows",
            os_version="",
            architecture="amd64",
            version="1.0.0",
            status="active",
            paused=False,
            last_seen_at=now - gone,
            paired_at=now - timedelta(days=9),
            resources=[],
        )
        found = bridge.agent_out(agent, timedelta(minutes=3), timedelta(hours=24), now)
        return found.online, found.overdue

    assert out(timedelta(minutes=1)) == (True, False)
    assert out(timedelta(hours=14)) == (False, False)  # an office's night
    assert out(timedelta(hours=24)) == (False, True)
