"""What a drive's sync fetches (P4-T8a, ADR-0147): changed versions only, streamed and hashed, a failing file alone."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, ClassVar

import pytest

from acquire_worker.drives import (
    VERSIONS,
    fetch_changed,
    merged_versions,
    pick_key,
    staging_key,
    versions_of,
)
from acquire_worker.egress import EgressPolicy, policy_for
from dcs_connector_sdk.drive import DriveConnector, FileTooLargeError, Pick, RemoteFile
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.types import ResolvedConfig
from dcs_contracts.workflows import DriveFile, drive_upload_id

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
        }
    ],
    "rate_limit": {"strategy": "header_retry_after", "default_rps": 5, "burst": 10, "scope": "credential"},
}


class FakeDrive(DriveConnector):
    id = "fake_drive"
    version = "1.0.0"
    BASE_URL = "https://drive.example.com"
    HOSTS = ("*.files.example.com", "dl.example.com", "*.com")
    CHECK: ClassVar[tuple[str, Mapping[str, str]]] = ("/check", {})
    SPEC_DOC = SPEC
    FILES: ClassVar[dict[str, tuple[str, bytes] | str]] = {}

    def stat(self, cfg: ResolvedConfig, pick: Pick) -> RemoteFile:
        found = self.FILES[pick.id]
        if isinstance(found, str):
            raise ConnectorError(found, stream="files")  # type: ignore[arg-type]
        return RemoteFile(pick.id, pick.name, found[0], len(found[1]), "text/csv", pick.drive_id)

    def download(self, cfg: ResolvedConfig, file: RemoteFile, max_bytes: int) -> Iterator[bytes]:
        found = self.FILES[file.id]
        assert not isinstance(found, str)
        if len(found[1]) > max_bytes:
            raise FileTooLargeError
        yield found[1][:3]
        yield found[1][3:]


def cfg(*picks: dict[str, str]) -> ResolvedConfig:
    return ResolvedConfig({"files": list(picks)}, "oauth2", {"access_token": "t"})


def run(
    versions: Mapping[str, str], *picks: dict[str, str], max_bytes: int = 1000
) -> tuple[Any, dict[str, Any]]:
    stored: dict[str, Any] = {}

    def put(key: str, path: Path, sha: str) -> None:
        data = path.read_bytes()
        assert hashlib.sha256(data).hexdigest() == sha
        stored[key] = data

    out = fetch_changed(
        FakeDrive(),
        cfg(*picks),
        versions,
        sync_run_id="run-1",
        tenant_id="t_abcdefghij",
        staging_prefix="staging/",
        max_bytes=max_bytes,
        put=put,
    )
    return out, stored


def test_only_a_changed_version_is_fetched_streamed_and_hashed_into_its_staging_key() -> None:
    FakeDrive.FILES = {"a": ("v2", b"id,amount\n1,10\n"), "b": ("v1", b"x\n")}
    out, stored = run(
        {"a": "v1", "d!1/b": "v1"},
        {"id": "a", "name": "a.csv"},
        {"id": "b", "name": "b.csv", "drive_id": "d!1"},
    )
    upload = drive_upload_id("run-1", "a", "v2")
    assert out.files == [
        DriveFile(upload, "a", "a.csv", "v2", 15, f"staging/drive/t_abcdefghij/{upload}", "text/csv")
    ]
    assert stored == {f"staging/drive/t_abcdefghij/{upload}": b"id,amount\n1,10\n"}
    outcome = out.outcome()
    assert (outcome.stream, outcome.status, outcome.pages, outcome.records) == ("files", "read", 2, 1)


def test_a_file_that_fails_is_counted_by_its_reason_and_the_rest_go_ahead() -> None:
    FakeDrive.FILES = {"a": ("v1", b"0123456789"), "gone": "not_found", "big": ("v1", b"x" * 50)}
    out, stored = run(
        {}, {"id": "gone", "name": "g"}, {"id": "big", "name": "b"}, {"id": "a", "name": "a"}, max_bytes=20
    )
    assert [f.key for f in out.files] == ["a"] and len(stored) == 1
    assert out.failed == {"not_found": 1, "file_too_large": 1}
    assert out.outcome().logs == {"not_found": 1, "file_too_large": 1}


def test_nothing_changed_is_empty_and_everything_failing_fails_by_the_first_reason() -> None:
    FakeDrive.FILES = {"a": ("v1", b"x"), "b": "forbidden", "c": "not_found"}
    unchanged, stored = run({"a": "v1"}, {"id": "a", "name": "a"})
    assert unchanged.outcome().status == "empty" and stored == {}
    failing, _ = run({}, {"id": "b", "name": "b"}, {"id": "c", "name": "c"})
    outcome = failing.outcome()
    assert (outcome.status, outcome.reason) == ("failed", "forbidden")


def test_versions_are_read_and_merged_without_trusting_the_cursor() -> None:
    assert versions_of(None) == {} and versions_of({"versions": "x"}) == {} and versions_of([1]) == {}
    assert versions_of({VERSIONS: {"a": "v1", "b": 2}}) == {"a": "v1"}
    files = [DriveFile("u", "a", "a.csv", "v3", 1, "k")]
    assert merged_versions({"a": "v1", "b": "v9"}, files) == {VERSIONS: {"a": "v3", "b": "v9"}}
    assert pick_key(Pick("i", "n", "d")) == "d/i" and pick_key(Pick("i", "n")) == "i"
    assert staging_key("staging/", "t_x", "u") == "staging/drive/t_x/u"


def test_a_drive_may_reach_a_domains_subdomains_but_never_a_whole_top_level_domain() -> None:
    policy = policy_for(FakeDrive, FakeDrive().spec(), cfg())
    assert policy.hosts == {"drive.example.com", "dl.example.com"}
    assert policy.domains == {"files.example.com"}  # "*.com" names no domain of its own
    assert policy.allows("x.files.example.com") and policy.allows("a.b.files.example.com")
    assert not policy.allows("files.example.com.evil.test") and not policy.allows("evilfiles.example.com")
    resolved = EgressPolicy(
        frozenset(),
        frozenset(),
        lambda host, port: [(0, 0, 0, "", ("10.0.0.1", port))],
        frozenset({"files.example.com"}),
    )
    with pytest.raises(ConnectorError) as private:
        resolved.addresses(
            "x.files.example.com", 443, "https"
        )  # a domain's host still needs public addresses
    assert private.value.reason == "blocked_address"
    with pytest.raises(ConnectorError):
        resolved.addresses("x.files.example.com", 80, "http")
