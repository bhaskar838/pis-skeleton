"""A Google Analytics 4 sync maps itself (P4-T7k, plan D9, ADR-0141): each stream of the connector's cassettes goes
the way an API batch goes (``golden.py``), and its template's spec is accepted without review and passes its dry
run.

``google_analytics_4.golden.json`` keeps, per table, the version and what the dry run loads. The cassettes are
synthetic, so it holds no one's data. ``DCS_UPDATE_GOLDEN=1`` rewrites it after a change to the templates, the
connector, Bronze, the profiler or the mapping step: read the diff.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from dcs_connector_google_analytics_4 import GoogleAnalytics4
from dcs_connector_sdk.types import ResolvedConfig
from mapping_worker.facts import Locale


def _golden() -> ModuleType:
    name = "connector_templates_golden"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name("golden.py"))
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


golden = _golden()
STREAMS = ("traffic_daily",)
CONFIG = ResolvedConfig(
    settings={"property_id": "312345678"},
    auth_type="oauth2",
    credentials={"access_token": "cassette-access-token"},
)
UNTEMPLATED: set[str] = set()


@pytest.fixture(scope="module")
def results(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    found: dict[str, Any] = golden.results(
        GoogleAnalytics4(clock=lambda: golden.NOW),
        CONFIG,
        STREAMS,
        tmp_path_factory.mktemp("google_analytics_4"),
        Locale("IN", "INR"),
    )
    return found


def test_every_stream_with_a_template_is_accepted_without_review_and_loads(results: dict[str, Any]) -> None:
    golden.accepted("google_analytics_4", results, STREAMS, UNTEMPLATED)


def test_the_rows_core_would_hold_are_the_golden_ones(results: dict[str, Any]) -> None:
    golden.check(Path(__file__).with_name("google_analytics_4.golden.json"), results)
