"""The Google Drive connector against its synthetic cassettes (P4-T8a, ADR-0147)."""

from __future__ import annotations

from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest
import requests

from dcs_connector_google_drive import GoogleDrive
from dcs_connector_google_drive.connector import XLSX
from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import load, scrub_errors
from dcs_connector_sdk.drive import DRIVE_CONNECTORS, FileTooLargeError, Pick, is_drive
from dcs_connector_sdk.oauth import load_providers
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.testing import replay_session
from dcs_connector_sdk.types import ResolvedConfig

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
OAUTH = ResolvedConfig(
    {"files": [{"id": "1XyZordersCsv", "name": "orders.csv"}]},
    "oauth2",
    {"access_token": "cassette-access-token"},
)
MB = 1 << 20


def connector(*names: str, attempts: int = 1) -> tuple[GoogleDrive, Any]:
    session, replay = replay_session(*(load(CASSETTES / f"{n}.json") for n in names), attempts=attempts)
    return GoogleDrive(session), replay


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "google_drive"]
    assert found.load() is GoogleDrive
    assert is_drive(GoogleDrive) and "google_drive" in DRIVE_CONNECTORS


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_and_holds_only_a_fake_token(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "google_drive" and tape.synthetic and scrub_errors(tape) == []


def test_the_spec_signs_in_through_its_provider_and_names_one_stream() -> None:
    spec = GoogleDrive().spec()
    assert [s["name"] for s in spec["streams"]] == ["files"]
    assert spec["auth"] == [{"type": "oauth2", "provider": "google"}]
    assert spec["config_schema"]["properties"] == {}
    assert load_providers()["google"].connector_scopes["google_drive"]["files"] == (
        "https://www.googleapis.com/auth/drive.file",
    )


def test_the_check_asks_once() -> None:
    drive, replay = connector("check")
    assert drive.check(OAUTH).ok and replay.unplayed() == []


def test_a_refused_token_fails_the_check_by_its_reason() -> None:
    drive, _ = connector()
    assert not drive.check(ResolvedConfig({}, "oauth2", {"access_token": "x"})).ok


def test_picks_are_checked_before_anything_is_asked() -> None:
    bad = ResolvedConfig({"files": []}, "oauth2", {"access_token": "cassette-access-token"})
    assert GoogleDrive().settings_errors(bad) == ["/settings/files: pick at least one file"]
    assert GoogleDrive().check(bad).reason == "invalid_settings"
    with pytest.raises(ConnectorError):
        GoogleDrive().picks(bad)
    with pytest.raises(ConnectorError):
        list(GoogleDrive().read(OAUTH, [], {}))


def test_a_stored_file_is_compared_by_its_checksum_and_fetched_whole() -> None:
    drive, _ = connector("files")
    found = drive.stat(OAUTH, Pick("1XyZordersCsv", "orders.csv"))
    assert (found.name, found.version, found.media_type) == (
        "orders.csv",
        "md5:5d41402abc4b2a76b9719d911017c592",
        "text/csv",
    )
    body = b"".join(drive.download(OAUTH, found, MB))
    assert body.startswith(b"order_id,order_date,amount")


def test_a_sheet_is_compared_by_its_version_and_exported_as_a_workbook() -> None:
    drive, _ = connector("files")
    sheet = drive.stat(OAUTH, Pick("1AbCsalesSheet", "Sales 2026"))
    assert (sheet.name, sheet.version, sheet.size, sheet.media_type) == (
        "Sales 2026.xlsx",
        "sheet-v42",
        None,
        XLSX,
    )
    assert b"".join(drive.download(OAUTH, sheet, MB)) == b"synthetic workbook bytes"


def test_a_file_no_longer_shared_is_not_found() -> None:
    drive, _ = connector("files")
    with pytest.raises(ConnectorError) as err:
        drive.stat(OAUTH, Pick("1GoneFile", "gone.csv"))
    assert err.value.reason == "not_found"


def test_a_file_past_the_limit_is_refused_before_or_while_it_is_read() -> None:
    drive, _ = connector("files")
    found = drive.stat(OAUTH, Pick("1XyZordersCsv", "orders.csv"))
    with pytest.raises(FileTooLargeError):
        list(drive.download(OAUTH, found, 10))
    with pytest.raises(FileTooLargeError):
        list(drive.download(OAUTH, found.__class__(found.id, found.name, found.version, None, None), 10))


def answer(status: int, body: dict[str, Any]) -> requests.Response:
    response = requests.Response()
    response.status_code, response._content = status, __import__("json").dumps(body).encode()
    return response


def test_googles_rate_limits_and_export_limit_are_read_by_their_reasons() -> None:
    drive = GoogleDrive()
    limited = answer(403, {"error": {"errors": [{"reason": "userRateLimitExceeded"}]}})
    assert drive.answer_status(limited) == 429
    assert (
        drive.reason_for(answer(403, {"error": {"errors": [{"reason": "exportSizeLimitExceeded"}]}}))
        == "file_too_large"
    )
    assert (
        drive.reason_for(answer(403, {"error": {"errors": [{"reason": "insufficientPermissions"}]}}))
        == "forbidden"
    )
    assert drive.answer_status(answer(403, {"error": {}})) == 403
    unreadable = requests.Response()
    unreadable.status_code, unreadable._content = 403, b"<html>"
    assert drive.answer_status(unreadable) == 403


def test_a_google_doc_holds_no_table_and_a_file_without_a_version_is_the_vendors_error() -> None:
    from dcs_connector_sdk.testing import cassette, interaction

    fields = {"fields": "id,name,mimeType,size,md5Checksum,version", "supportsAllDrives": "true"}
    tape = cassette(
        "google_drive",
        interaction(
            "/drive/v3/files/doc",
            fields,
            headers={"Authorization": "Bearer cassette-access-token"},
            json={
                "id": "doc",
                "name": "Notes",
                "mimeType": "application/vnd.google-apps.document",
                "version": "3",
            },
        ),
        interaction(
            "/drive/v3/files/odd",
            fields,
            headers={"Authorization": "Bearer cassette-access-token"},
            json={"id": "odd", "name": "x.csv", "mimeType": "text/csv"},
        ),
    )
    session, _ = replay_session(tape, attempts=1)
    with pytest.raises(ConnectorError) as doc:
        GoogleDrive(session).stat(OAUTH, Pick("doc", "Notes"))
    assert doc.value.reason == "invalid_settings"
    with pytest.raises(ConnectorError) as odd:
        GoogleDrive(session).stat(OAUTH, Pick("odd", "x.csv"))
    assert odd.value.reason == "vendor_error"


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(GoogleDrive, OAUTH, CASSETTES, now=datetime(2026, 3, 10, tzinfo=UTC)) == []
