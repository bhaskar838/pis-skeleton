"""Drive connectors' common part (P4-T8a, ADR-0147): picks as a picker answers them, the size limit, the one stream."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, ClassVar

import pytest

from dcs_connector_sdk.drive import (
    MAX_PICKS,
    DriveConnector,
    FileTooLargeError,
    Pick,
    RemoteFile,
    is_drive,
    picks_of,
)
from dcs_connector_sdk.rest import ConnectorError, RestConnector
from dcs_connector_sdk.types import ResolvedConfig

SPEC = {
    "connector_spec_version": "1.0",
    "connector": "fake_drive",
    "version": "1.0.0",
    "auth": [{"type": "oauth2", "provider": "google"}],
    "config_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    "streams": [
        {
            "name": "files",
            "title": "Picked files",
            "primary_key": ["id"],
            "cursor_field": None,
            "default": True,
            "history": "all",
        }
    ],
    "rate_limit": {"strategy": "header_retry_after", "default_rps": 5, "burst": 10, "scope": "credential"},
}


class FakeDrive(DriveConnector):
    id = "fake_drive"
    version = "1.0.0"
    BASE_URL = "https://drive.example.com"
    CHECK: ClassVar[tuple[str, Mapping[str, str]]] = ("/check", {})
    SPEC_DOC = SPEC


def cfg(files: Any, base_url: str | None = None) -> ResolvedConfig:
    return ResolvedConfig({"files": files}, "oauth2", {"access_token": "cassette-token"}, base_url)


def test_picks_are_read_as_a_picker_answers_them() -> None:
    assert picks_of(
        {"files": [{"id": "a1", "name": "a.csv"}, {"id": "b", "name": "b.xlsx", "drive_id": "d!1"}]}
    ) == [
        Pick("a1", "a.csv"),
        Pick("b", "b.xlsx", "d!1"),
    ]


@pytest.mark.parametrize(
    ("files", "error"),
    [
        (None, "pick at least one file"),
        ([], "pick at least one file"),
        ([{"id": f"f{i}", "name": "x"} for i in range(MAX_PICKS + 1)], f"pick at most {MAX_PICKS} files"),
        (["a"], "a pick is an object"),
        ([{"id": "../etc", "name": "x"}], "a pick's id is the vendor's file ID"),
        ([{"id": "a b", "name": "x"}], "a pick's id is the vendor's file ID"),
        ([{"id": "a", "name": ""}], "a pick's name has 1 to 255 characters"),
        ([{"id": "a", "name": "x", "drive_id": "d/1"}], "a pick's drive_id is the vendor's drive ID"),
        ([{"id": "a", "name": "x"}, {"id": "a", "name": "y"}], "a file is picked once"),
    ],
)
def test_anything_a_picker_could_not_have_answered_is_refused(files: Any, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        picks_of({"files": files})


def test_a_drive_has_one_stream_of_files_and_no_settings_beside_its_picks() -> None:
    drive = FakeDrive()
    assert is_drive(FakeDrive) and not is_drive(RestConnector)
    assert [s["name"] for s in drive.spec()["streams"]] == ["files"]
    assert drive.settings_errors(cfg([{"id": "a", "name": "a.csv"}])) == []
    assert drive.settings_errors(cfg([])) == ["/settings/files: pick at least one file"]
    assert drive.picks(cfg([{"id": "a", "name": "a.csv"}])) == [Pick("a", "a.csv")]
    with pytest.raises(ConnectorError):
        drive.picks(cfg("not a list"))
    assert drive.headers(cfg([]))["Authorization"] == "Bearer cassette-token"
    assert drive.auth(cfg([])) is None


def test_a_full_address_is_kept_and_a_path_is_at_the_base() -> None:
    drive = FakeDrive()
    assert drive._url(cfg([]), "https://content.example.com/x") == "https://content.example.com/x"
    assert drive._url(cfg([]), "/files/a") == "https://drive.example.com/files/a"
    simulated = cfg([], "http://vendor-sim:8090/api/fake_drive")
    assert (
        drive._url(simulated, "http://vendor-sim:8090/api/fake_drive/dl")
        == "http://vendor-sim:8090/api/fake_drive/dl"
    )
    assert drive._url(simulated, "/files/a") == "http://vendor-sim:8090/api/fake_drive/files/a"


def test_what_a_subclass_answers_is_its_own_and_a_declared_size_is_checked_first() -> None:
    drive = FakeDrive()
    with pytest.raises(NotImplementedError):
        drive.stat(cfg([]), Pick("a", "a.csv"))
    big = RemoteFile("a", "a.csv", "v1", 11, "text/csv")
    with pytest.raises(NotImplementedError):
        drive.download_request(cfg([]), big)
    with pytest.raises(FileTooLargeError) as err:
        list(drive.download(cfg([]), big, 10))
    assert err.value.reason == "file_too_large" and err.value.stream == "files"
    with pytest.raises(ConnectorError):
        list(drive.read(cfg([]), [], {}))


def test_a_drive_lists_nothing_unless_it_says_how() -> None:
    with pytest.raises(ConnectorError):
        FakeDrive().browse(cfg([]), None)
