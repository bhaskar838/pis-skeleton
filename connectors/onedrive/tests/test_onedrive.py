"""The OneDrive and SharePoint connector against its synthetic cassettes (P4-T8a, ADR-0147)."""

from __future__ import annotations

from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest

from dcs_connector_onedrive import OneDrive
from dcs_connector_sdk.cassette import load, scrub_errors
from dcs_connector_sdk.drive import DRIVE_CONNECTORS, Pick, is_drive
from dcs_connector_sdk.oauth import load_providers
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.testing import cassette, interaction, replay_session
from dcs_connector_sdk.types import ResolvedConfig

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
OAUTH = ResolvedConfig(
    {"files": [{"id": "01STOCKCSV", "name": "stock.csv", "drive_id": "b!cassetteDrive"}]},
    "oauth2",
    {"access_token": "cassette-access-token"},
)
MB = 1 << 20


def connector(*names: str, attempts: int = 1) -> tuple[OneDrive, Any]:
    session, replay = replay_session(*(load(CASSETTES / f"{n}.json") for n in names), attempts=attempts)
    return OneDrive(session), replay


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "onedrive"]
    assert found.load() is OneDrive
    assert is_drive(OneDrive) and "onedrive" in DRIVE_CONNECTORS


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_and_holds_only_a_fake_token(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "onedrive" and tape.synthetic and scrub_errors(tape) == []


def test_the_spec_signs_in_through_its_provider_and_names_one_stream() -> None:
    spec = OneDrive().spec()
    assert [s["name"] for s in spec["streams"]] == ["files"]
    assert spec["auth"] == [{"type": "oauth2", "provider": "microsoft"}]
    assert spec["config_schema"]["properties"] == {}
    assert load_providers()["microsoft"].connector_scopes["onedrive"]["files"] == (
        "offline_access",
        "Files.Read.All",
    )


def test_the_check_asks_once() -> None:
    drive, replay = connector("check")
    assert drive.check(OAUTH).ok and replay.unplayed() == []


def test_a_refused_token_fails_the_check_by_its_reason() -> None:
    drive, _ = connector()
    assert not drive.check(ResolvedConfig({}, "oauth2", {"access_token": "x"})).ok


def test_picks_are_checked_before_anything_is_asked() -> None:
    bad = ResolvedConfig({"files": []}, "oauth2", {"access_token": "cassette-access-token"})
    assert OneDrive().settings_errors(bad) == ["/settings/files: pick at least one file"]
    assert OneDrive().check(bad).reason == "invalid_settings"
    with pytest.raises(ConnectorError):
        OneDrive().picks(bad)
    with pytest.raises(ConnectorError):
        list(OneDrive().read(OAUTH, [], {}))


def test_a_file_is_compared_by_its_content_tag_and_fetched_from_its_drive() -> None:
    drive, _ = connector("files")
    found = drive.stat(OAUTH, Pick("01STOCKCSV", "stock.csv", "b!cassetteDrive"))
    assert (found.name, found.version, found.media_type, found.drive_id) == (
        "stock.csv",
        '"c:{86EB4C8E-D20D-46B9-AD41-23B8868DDA8A},3"',
        "text/csv",
        "b!cassetteDrive",
    )
    assert b"".join(drive.download(OAUTH, found, MB)).startswith(b"order_id")


def test_a_folder_or_a_pick_without_its_drive_is_refused() -> None:
    drive, _ = connector("files")
    for pick in (Pick("01AFOLDER", "Reports", "b!cassetteDrive"), Pick("01STOCKCSV", "stock.csv")):
        with pytest.raises(ConnectorError) as err:
            drive.stat(OAUTH, pick)
        assert err.value.reason == "invalid_settings"


def test_a_file_without_a_content_tag_is_the_vendors_error() -> None:
    tape = cassette(
        "onedrive",
        interaction(
            "/v1.0/drives/d/items/i",
            {"$select": "id,name,size,cTag,file"},
            headers={"Authorization": "Bearer cassette-access-token"},
            json={"id": "i", "name": "a.csv", "file": {}},
        ),
    )
    session, _ = replay_session(tape, attempts=1)
    with pytest.raises(ConnectorError) as err:
        OneDrive(session).stat(OAUTH, Pick("i", "a.csv", "d"))
    assert err.value.reason == "vendor_error"


def test_its_download_hosts_are_whole_domains_for_the_egress_guard() -> None:
    assert set(OneDrive.HOSTS) == {"*.sharepoint.com", "*.1drv.com", "*.livefilestore.com"}
    assert (
        OneDrive()._url(OAUTH, "https://contoso-my.sharepoint.com/x") == "https://contoso-my.sharepoint.com/x"
    )
