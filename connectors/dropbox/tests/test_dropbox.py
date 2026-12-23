"""The Dropbox connector against its synthetic cassettes (P4-T8a, ADR-0147)."""

from __future__ import annotations

from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest
import requests

from dcs_connector_dropbox import Dropbox
from dcs_connector_dropbox.connector import CONTENT_HOST
from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import load, scrub_errors
from dcs_connector_sdk.drive import DRIVE_CONNECTORS, Pick, is_drive
from dcs_connector_sdk.oauth import load_providers
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.testing import cassette, replay_session
from dcs_connector_sdk.types import ResolvedConfig

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
OAUTH = ResolvedConfig(
    {"files": [{"id": "id:a4ayc_80_OEAAAAAAAAAXw", "name": "payroll.csv"}]},
    "oauth2",
    {"access_token": "cassette-access-token"},
)
MB = 1 << 20


def connector(*names: str, attempts: int = 1) -> tuple[Dropbox, Any]:
    session, replay = replay_session(*(load(CASSETTES / f"{n}.json") for n in names), attempts=attempts)
    return Dropbox(session), replay


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "dropbox"]
    assert found.load() is Dropbox
    assert is_drive(Dropbox) and "dropbox" in DRIVE_CONNECTORS


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_and_holds_only_a_fake_token(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "dropbox" and tape.synthetic and scrub_errors(tape) == []


def test_the_spec_signs_in_through_its_provider_and_names_one_stream() -> None:
    spec = Dropbox().spec()
    assert [s["name"] for s in spec["streams"]] == ["files"]
    assert spec["auth"] == [{"type": "oauth2", "provider": "dropbox"}]
    assert spec["config_schema"]["properties"] == {}
    assert load_providers()["dropbox"].connector_scopes["dropbox"]["files"] == (
        "account_info.read",
        "files.metadata.read",
        "files.content.read",
    )


def test_the_check_asks_once() -> None:
    drive, replay = connector("check")
    assert drive.check(OAUTH).ok and replay.unplayed() == []


def test_a_refused_token_fails_the_check_by_its_reason() -> None:
    drive, _ = connector()
    assert not drive.check(ResolvedConfig({}, "oauth2", {"access_token": "x"})).ok


def test_picks_are_checked_before_anything_is_asked() -> None:
    bad = ResolvedConfig({"files": []}, "oauth2", {"access_token": "cassette-access-token"})
    assert Dropbox().settings_errors(bad) == ["/settings/files: pick at least one file"]
    assert Dropbox().check(bad).reason == "invalid_settings"
    with pytest.raises(ConnectorError):
        Dropbox().picks(bad)
    with pytest.raises(ConnectorError):
        list(Dropbox().read(OAUTH, [], {}))


def test_a_file_is_compared_by_its_content_hash_and_fetched_from_the_content_host() -> None:
    drive, _ = connector("files")
    found = drive.stat(OAUTH, Pick("id:a4ayc_80_OEAAAAAAAAAXw", "payroll.csv"))
    assert (found.name, found.version) == (
        "payroll.csv",
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    )
    assert b"".join(drive.download(OAUTH, found, MB)).startswith(b"order_id")
    method, url, _ = drive.download_request(OAUTH, found)
    assert (method, url) == ("POST", f"{CONTENT_HOST}/2/files/download")
    simulated = ResolvedConfig(
        OAUTH.settings, "oauth2", OAUTH.credentials, "http://vendor-sim:8090/api/dropbox"
    )
    assert (
        drive.download_request(simulated, found)[1] == "http://vendor-sim:8090/api/dropbox/2/files/download"
    )


def test_a_path_not_found_is_read_as_404() -> None:
    drive, _ = connector("files")
    with pytest.raises(ConnectorError) as err:
        drive.stat(OAUTH, Pick("id:gone", "gone.csv"))
    assert err.value.reason == "not_found"


def test_a_folder_and_an_answer_without_a_hash_are_refused() -> None:
    folder = {
        "request": {
            "method": "POST",
            "path": "/2/files/get_metadata",
            "headers": {"Authorization": "Bearer cassette-access-token"},
            "json": {"path": "id:dir"},
        },
        "response": {"status": 200, "json": {".tag": "folder", "name": "Reports"}},
    }
    odd = {
        "request": {
            "method": "POST",
            "path": "/2/files/get_metadata",
            "headers": {"Authorization": "Bearer cassette-access-token"},
            "json": {"path": "id:odd"},
        },
        "response": {"status": 200, "json": {".tag": "file", "name": "a.csv"}},
    }
    session, _ = replay_session(cassette("dropbox", folder, odd), attempts=1)
    with pytest.raises(ConnectorError) as err:
        Dropbox(session).stat(OAUTH, Pick("id:dir", "Reports"))
    assert err.value.reason == "invalid_settings"
    with pytest.raises(ConnectorError) as bad:
        Dropbox(session).stat(OAUTH, Pick("id:odd", "a.csv"))
    assert bad.value.reason == "vendor_error"


def test_the_check_wants_its_query_echoed() -> None:
    wrong = {
        "request": {
            "method": "POST",
            "path": "/2/check/user",
            "headers": {"Authorization": "Bearer cassette-access-token"},
            "json": {"query": "dcs"},
        },
        "response": {"status": 200, "json": {"result": "other"}},
    }
    session, _ = replay_session(cassette("dropbox", wrong), attempts=1)
    assert Dropbox(session).check(OAUTH).reason == "vendor_error"
    garbled = {"request": wrong["request"], "response": {"status": 200, "body": "not json"}}
    session, _ = replay_session(cassette("dropbox", garbled), attempts=1)
    assert Dropbox(session).check(OAUTH).reason == "vendor_error"


def test_an_unreadable_409_keeps_its_status() -> None:
    response = requests.Response()
    response.status_code, response._content = 409, b"<html>"
    assert Dropbox().answer_status(response) == 409


def test_a_refused_token_or_no_answer_fails_the_check_by_its_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    refused = {
        "request": {
            "method": "POST",
            "path": "/2/check/user",
            "headers": {"Authorization": "Bearer cassette-access-token"},
            "json": {"query": "dcs"},
        },
        "response": {"status": 401, "json": {"error_summary": "invalid_access_token/"}},
    }
    session, _ = replay_session(cassette("dropbox", refused), attempts=1)
    assert Dropbox(session).check(OAUTH).reason == "unauthorized"

    def down(*args: Any, **kwargs: Any) -> None:
        raise requests.ConnectionError

    drive = Dropbox()
    monkeypatch.setattr(drive.session, "post", down)
    assert drive.check(OAUTH).reason == "unreachable"

    def guarded(*args: Any, **kwargs: Any) -> None:
        raise ConnectorError("blocked_address")

    monkeypatch.setattr(drive.session, "post", guarded)
    assert drive.check(OAUTH).reason == "blocked_address"


def test_the_listing_follows_the_cursor_and_leaves_deleted_entries_out() -> None:
    drive, replay = connector("browse")
    top = drive.browse(OAUTH, None)
    assert [(e.id, e.name, e.folder, e.size) for e in top.entries] == [
        ("id:folderAccounts", "Accounts", True, None),
        ("id:a4ayc_80_OEAAAAAAAAAXw", "payroll.csv", False, 80),
        ("id:salesXlsx", "sales.xlsx", False, 3000),
    ]
    assert not top.more
    assert drive.browse(OAUTH, Pick("id:folderAccounts", "Accounts")).entries == []
    assert replay.unplayed() == []


def test_a_long_folder_stops_at_the_limit_and_says_there_is_more(monkeypatch: pytest.MonkeyPatch) -> None:
    import dcs_connector_dropbox.connector as module

    monkeypatch.setattr(module, "MAX_ENTRIES", 1)
    drive, _ = connector("browse")
    listing = drive.browse(OAUTH, None)
    assert len(listing.entries) == 1 and listing.more


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(Dropbox, OAUTH, CASSETTES, now=datetime(2026, 3, 10, tzinfo=UTC)) == []
