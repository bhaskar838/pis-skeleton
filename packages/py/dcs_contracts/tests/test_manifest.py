"""Ingestion Manifest: the schemas accept what §17.1 describes and nothing else (P1-T10, ADR-0017; v2, ADR-0193)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from dcs_contracts import manifest as m

ROOT = Path(__file__).resolve().parents[4]
SHA = "sha256:" + "ab" * 32


def api_manifest() -> dict[str, Any]:
    """SPEC §17.1's example with real values where the spec elides them."""
    return {
        "manifest_version": "1.0",
        "batch_id": "0193f0e2-7a1c-7c3e-9a51-2b6f1d9e4a10",
        "tenant_id": "t_k3x9a0b2c4",
        "source_id": "src_hubspot_01",
        "channel": "API",
        "connector": {"id": "hubspot", "version": "1.4.2"},
        "extracted_at": "2026-11-05T10:12:00Z",
        "window": {"from": "2026-11-05T09:00:00Z", "to": "2026-11-05T10:12:00Z", "mode": "incremental"},
        "streams": [
            {
                "stream": "contacts",
                "primary_key": ["id"],
                "cursor_field": "updatedAt",
                "landing_uris": [
                    "s3://dcs-data/tenants/t_k3x9a0b2c4/landing/src_hubspot_01/contacts/p-0001.jsonl.zst"
                ],
                "bronze_uri": "s3://dcs-data/tenants/t_k3x9a0b2c4/bronze/src_hubspot_01/contacts/batch=0193f0e2/",
                "row_count": 1834,
                "schema_snapshot_hash": SHA,
                "checksums": {"bronze": SHA},
                "state_after": {"updatedAt": "2026-11-05T10:11:58Z"},
                "warnings": [],
            }
        ],
        "consent_record_id": "cr_01",
        "producer": {
            "service": "acquire-worker",
            "version": "0.4.0",
            "workflow_id": "wf:sync:t_k3x9a0b2c4:src_hubspot_01:1",
        },
    }


def file_manifest() -> dict[str, Any]:
    return {
        "manifest_version": "1.0",
        "batch_id": "0193f0e2-7a1c-7c3e-9a51-2b6f1d9e4a11",
        "tenant_id": "t_k3x9a0b2c4",
        "source_id": "7f6c1a52-3a4b-4c1d-9e2f-0a1b2c3d4e5f",
        "channel": "FILE",
        "connector": {"id": "spreadsheet", "version": "1"},
        "extracted_at": "2026-12-03T10:00:00.123456+00:00",
        "streams": [
            {
                "stream": "t001_members_jan",
                "source_locator": {
                    "file": "सदस्य members.xlsx",
                    "sheet": "Jan",
                    "range": "A3:K412",
                    "table": 1,
                },
                "landing_uris": ["s3://dcs-data/tenants/t_k3x9a0b2c4/landing/src/upload"],
                "bronze_uri": "s3://dcs-data/tenants/t_k3x9a0b2c4/bronze/src/t001_members_jan/batch=b/",
                "row_count": 410,
                "schema_snapshot_hash": SHA,
                "checksums": {"bronze": SHA, "landing": SHA},
                "warnings": ["2 blank rows skipped"],
            }
        ],
        "consent_record_id": None,
        "producer": {
            "service": "parse-worker",
            "version": "0.0.1",
            "workflow_id": "wf:ingest:t_k3x9a0b2c4:u",
        },
    }


def database_manifest() -> dict[str, Any]:
    """An order's lines, whose database declares which order each belongs to."""
    doc = api_manifest() | {"manifest_version": "2.0", "channel": "DATABASE"}
    doc["connector"] = {"id": "postgres", "version": "1.0.0"}
    doc["streams"][0] |= {
        "stream": "order_items",
        "primary_key": ["order_id", "line_no"],
        "foreign_keys": [{"columns": ["order_id"], "stream": "orders", "referred_columns": ["id"]}],
    }
    return doc


def test_the_package_ships_the_contracts_unchanged() -> None:
    for version, name in m.VERSIONS.items():
        shipped = Path(m.__file__).parent / "schemas" / name
        assert shipped.read_bytes() == (ROOT / "contracts" / name).read_bytes(), "run make codegen"
        assert m.schema(version)["properties"]["manifest_version"] == {"const": version}
    assert m.schema()["$id"] == m.SCHEMA_ID
    assert list(m.VERSIONS)[-1] == m.LATEST


def test_v2_is_v1_with_the_foreign_keys_of_a_stream() -> None:
    v1, v2 = m.schema("1.0"), m.schema("2.0")
    for name, rule in v1["properties"].items():
        assert name == "manifest_version" or v2["properties"][name] == rule, name
    assert set(v2["properties"]) == set(v1["properties"]) and v2["required"] == v1["required"]
    assert set(v2["$defs"]) - set(v1["$defs"]) == {"foreign_key"}
    stream = dict(v2["$defs"]["stream"]["properties"])
    assert stream.pop("foreign_keys") and stream == v1["$defs"]["stream"]["properties"]
    assert v2["$defs"]["stream"]["required"] == v1["$defs"]["stream"]["required"]


def test_only_what_says_a_foreign_key_is_written_as_v2() -> None:
    doc = database_manifest()
    assert m.version_for(doc["streams"]) == "2.0"
    assert m.version_for(api_manifest()["streams"]) == m.version_for([]) == "1.0"
    assert m.manifest_errors(doc | {"manifest_version": "1.0"}) == ["/streams/0: additionalProperties"]


@pytest.mark.parametrize(
    ("key", "error"),
    [
        ({"stream": "Orders"}, "/streams/0/foreign_keys/0/stream: pattern"),
        ({"columns": []}, "/streams/0/foreign_keys/0/columns: minItems"),
        ({"columns": ["a", "a"]}, "/streams/0/foreign_keys/0/columns: uniqueItems"),
        ({"referred_columns": [""]}, "/streams/0/foreign_keys/0/referred_columns/0: minLength"),
        ({"on_delete": "cascade"}, "/streams/0/foreign_keys/0: additionalProperties"),
    ],
)
def test_a_foreign_key_that_is_none_is_refused(key: dict[str, Any], error: str) -> None:
    doc = database_manifest()
    doc["streams"][0]["foreign_keys"][0] |= key
    assert m.manifest_errors(doc) == [error]


@pytest.mark.parametrize("build", [api_manifest, file_manifest, database_manifest])
def test_valid_manifests_pass(build: Any) -> None:
    doc = build()
    assert m.manifest_errors(doc) == []
    assert m.validate_manifest(doc) is doc


def test_the_minimal_manifest_needs_no_optional_field() -> None:
    doc = file_manifest()
    for key in ("connector", "consent_record_id"):
        del doc[key]
    del doc["streams"][0]["source_locator"]
    del doc["streams"][0]["checksums"]["landing"]
    assert m.manifest_errors(doc) == []


def broken(path: list[str | int], value: Any = None, *, delete: bool = False) -> dict[str, Any]:
    doc = file_manifest()
    target: Any = doc
    for key in path[:-1]:
        target = target[key]
    if delete:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    return doc


@pytest.mark.parametrize(
    ("doc", "error"),
    [
        (broken(["manifest_version"], "1.1"), "/manifest_version: const"),
        (broken(["batch_id"], "0193F0E2-7A1C-7C3E-9A51-2B6F1D9E4A11"), "/batch_id: pattern"),
        (broken(["tenant_id"], "t_9x2k"), "/tenant_id: pattern"),
        (broken(["source_id"], "../other"), "/source_id: pattern"),
        (broken(["channel"], "EMAIL"), "/channel: enum"),
        (broken(["extracted_at"], "2026-12-03 10:00:00"), "/extracted_at: pattern"),
        (broken(["extracted_at"], "2026-13-03T10:00:00Z"), "/extracted_at: format"),
        (broken(["streams"], []), "/streams: minItems"),
        (broken(["producer"], delete=True), "/: required"),
        (broken(["surprise"], 1), "/: additionalProperties"),
        (broken(["window"], {"mode": "sometimes"}), "/window/mode: enum"),
        (broken(["streams", 0, "stream"], "T001 Members"), "/streams/0/stream: pattern"),
        (broken(["streams", 0, "stream"], "t001__x"), "/streams/0/stream: pattern"),
        (broken(["streams", 0, "row_count"], -1), "/streams/0/row_count: minimum"),
        (broken(["streams", 0, "row_count"], 1.5), "/streams/0/row_count: type"),
        (
            broken(["streams", 0, "bronze_uri"], "s3://dcs-data/tenants/x/bronze/s/t001"),
            "/streams/0/bronze_uri: pattern",
        ),
        (
            broken(["streams", 0, "landing_uris"], ["https://example.com/a"]),
            "/streams/0/landing_uris/0: pattern",
        ),
        (broken(["streams", 0, "landing_uris"], []), "/streams/0/landing_uris: minItems"),
        (
            broken(["streams", 0, "schema_snapshot_hash"], "ab" * 32),
            "/streams/0/schema_snapshot_hash: pattern",
        ),
        (broken(["streams", 0, "checksums", "bronze"], "md5:00"), "/streams/0/checksums/bronze: pattern"),
        (broken(["streams", 0, "checksums", "crc"], SHA), "/streams/0/checksums: additionalProperties"),
        (broken(["streams", 0, "warnings"], delete=True), "/streams/0: required"),
        (broken(["streams", 0, "source_locator"], {}), "/streams/0/source_locator: minProperties"),
        (
            broken(["streams", 0, "source_locator", "Sheet Name"], "x"),
            "/streams/0/source_locator: propertyNames.pattern",
        ),
        (broken(["streams", 0, "source_locator", "cell"], 1.5), "/streams/0/source_locator/cell: type"),
        (broken(["streams", 0, "primary_key"], ["id", "id"]), "/streams/0/primary_key: uniqueItems"),
        (broken(["producer", "service"], "Parse Worker"), "/producer/service: pattern"),
    ],
)
def test_invalid_manifests_name_the_path_and_rule(doc: dict[str, Any], error: str) -> None:
    errors = m.manifest_errors(doc)
    assert error in errors
    with pytest.raises(m.ManifestError) as exc:
        m.validate_manifest(doc)
    assert error in exc.value.errors


def test_errors_never_quote_values() -> None:
    doc = file_manifest()
    doc["streams"][0]["source_locator"]["file"] = {"name": "Asha Verma salary.xlsx"}
    doc["streams"][0]["warnings"] = ["Asha Verma salary" * 100]
    errors = m.manifest_errors(doc)
    assert errors == ["/streams/0/source_locator/file: type", "/streams/0/warnings/0: maxLength"]
    assert "Asha" not in str(m.ManifestError(errors))


def test_errors_are_capped() -> None:
    doc = file_manifest()
    doc["streams"] = [copy.deepcopy(doc["streams"][0]) | {"row_count": -1} for _ in range(m.MAX_ERRORS + 5)]
    assert len(m.manifest_errors(doc)) == m.MAX_ERRORS


def test_canonical_bytes_are_stable_and_validated() -> None:
    doc = file_manifest()
    reordered = dict(reversed(list(doc.items())))
    assert m.manifest_bytes(doc) == m.manifest_bytes(reordered)
    assert json.loads(m.manifest_bytes(doc)) == doc
    assert "सदस्य".encode() in m.manifest_bytes(doc)  # UTF-8, not escaped
    with pytest.raises(m.ManifestError):
        m.manifest_bytes(broken(["channel"], "EMAIL"))


def test_the_command_line_validator(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    good, bad, junk = tmp_path / "good.json", tmp_path / "bad.json", tmp_path / "junk.json"
    good.write_text(json.dumps(file_manifest()), encoding="utf-8")
    bad.write_text(json.dumps(broken(["channel"], "EMAIL")), encoding="utf-8")
    junk.write_text("{", encoding="utf-8")

    assert m.main([str(good)]) == 0
    assert capsys.readouterr().out == f"{good}: ok\n"
    assert m.main([str(good), str(bad), str(junk), str(tmp_path / "missing.json")]) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[1] == f"{bad}: /channel: enum"
    assert out[2] == f"{junk}: unreadable (JSONDecodeError)"
    assert out[3].endswith("unreadable (FileNotFoundError)")
    assert m.main([]) == 2


def test_workflow_inputs_are_plain_strings() -> None:
    from dataclasses import asdict

    from dcs_contracts.workflows import INGEST_FILE_WORKFLOW, INGEST_TASK_QUEUE, IngestFileInput

    inp = IngestFileInput("u", "o", "t_k3x9a0b2c4", "s", "r")
    assert asdict(inp) == {
        "upload_id": "u",
        "org_id": "o",
        "tenant_id": "t_k3x9a0b2c4",
        "source_id": "s",
        "sync_run_id": "r",
    }
    assert (INGEST_FILE_WORKFLOW, INGEST_TASK_QUEUE) == ("IngestFileWorkflow", "ingest")


def test_a_sync_is_named_by_its_source() -> None:
    from dataclasses import asdict

    from dcs_contracts.workflows import (
        ACQUIRE_TASK_QUEUE,
        SYNC_SOURCE_WORKFLOW,
        SyncSourceInput,
        sync_workflow_id,
    )

    inp = SyncSourceInput("o", "t_k3x9a0b2c4", "s", "r")
    assert asdict(inp) == {
        "org_id": "o",
        "tenant_id": "t_k3x9a0b2c4",
        "source_id": "s",
        "sync_run_id": "r",
        "full_refresh": [],
        "inbox": [],  # the webhook inbox's keys (ADR-0127): none for a scheduled or manual sync
    }
    assert (SYNC_SOURCE_WORKFLOW, ACQUIRE_TASK_QUEUE) == ("SyncSourceWorkflow", "acquire")
    assert sync_workflow_id("t_k3x9a0b2c4", "s") == "wf:sync:t_k3x9a0b2c4:s"  # one sync of a source at a time


def test_a_credential_travels_as_a_box_only() -> None:
    from dataclasses import fields

    from dcs_contracts.workflows import STORE_CREDENTIAL_WORKFLOW, StoreCredentialInput, StoreCredentialResult

    assert STORE_CREDENTIAL_WORKFLOW == "StoreCredentialWorkflow"
    assert [f.name for f in fields(StoreCredentialInput)] == [
        "org_id",
        "tenant_id",
        "source_id",
        "kind",
        "box",
    ]
    assert StoreCredentialResult(True) == StoreCredentialResult(True, False, 0)


def test_a_key_pair_answers_its_public_half_only() -> None:
    from dataclasses import fields

    from dcs_contracts.workflows import MAKE_KEY_PAIR_WORKFLOW, MakeKeyPairInput, MakeKeyPairResult

    assert MAKE_KEY_PAIR_WORKFLOW == "MakeKeyPairWorkflow"
    assert [f.name for f in fields(MakeKeyPairInput)] == ["org_id", "tenant_id", "source_id", "kind"]
    assert MakeKeyPairInput("o", "t", "s").kind == "source_auth"
    assert [f.name for f in fields(MakeKeyPairResult)] == ["public_key", "stored_at", "rotated"]
