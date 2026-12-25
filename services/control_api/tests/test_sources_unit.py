"""Sources (P1-T12b2, ADR-0039) without a database: why a run stopped, when it may run again, the PATCH body."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import ValidationError

from control_api.connectors import config_problems, connector_out, credential_problems, transit_recipient
from control_api.models import ConnectorVersion, Source, SyncRun, Upload
from control_api.schemas import ApiSourceIn, SourcePatch, SourceSyncIn
from control_api.sources import RETRYABLE, _detail, _reason, _retryable, _run_out, _streams, api_view
from dcs_contracts.connector_spec import ConnectorSpec


def run(
    status: str = "failed", stats: dict[str, Any] | None = None, error: dict[str, Any] | None = None
) -> SyncRun:
    return SyncRun(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        source_id=uuid.uuid4(),
        trigger="upload",
        status=status,
        stats=stats or {},
        error=error,
        created_at=datetime.now(UTC),
    )


def upload(r: SyncRun | None, **extra: Any) -> Upload:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "filename": "stock.csv",
        "status": "failed",
        "sync_run_id": r.id if r else None,
        "landing_key": "tenants/t/landing/x",
        "sha256": "ab" * 32,
        "error": None,
    } | extra
    return Upload(**values)


def test_the_reason_comes_from_the_run_then_its_file() -> None:
    assert _reason(run(error={"code": "INTERNAL_ERROR"}), None) == "INTERNAL_ERROR"
    assert _reason(run("quarantined", {"reason": "CORRUPT_FILE"}), None) == "CORRUPT_FILE"
    older = run("quarantined")  # finished before runs kept their reason
    assert _reason(older, upload(older, error={"code": "PARSE_TIMEOUT"})) == "PARSE_TIMEOUT"
    assert _reason(older, upload(None, error={"code": "PARSE_TIMEOUT"})) is None  # the file moved on
    ok = run("succeeded", {"outcome": "ingested"})
    assert _reason(ok, upload(ok, error={"code": "x"})) is None


def test_only_passing_failures_of_the_latest_stored_run_retry() -> None:
    # A second attempt may pass: our own errors, the sandbox stopping, a parser family switched off (ADR-0040).
    assert {"INTERNAL_ERROR", "PARSE_FAILED", "PARSE_TIMEOUT", "PARSER_DISABLED"} == RETRYABLE
    r = run(error={"code": "INTERNAL_ERROR"})
    assert _retryable(r, upload(r), "INTERNAL_ERROR")
    assert not _retryable(r, upload(r), "CORRUPT_FILE")
    assert not _retryable(r, None, "INTERNAL_ERROR")
    assert not _retryable(r, upload(None), "INTERNAL_ERROR")  # not the file's latest run
    assert not _retryable(r, upload(r, landing_key=None), "INTERNAL_ERROR")  # never stored
    assert not _retryable(r, upload(r, sha256=None), "INTERNAL_ERROR")
    assert not _retryable(r, upload(r, status="ingesting"), "INTERNAL_ERROR")
    queued = run("queued")
    assert not _retryable(queued, upload(queued), "INTERNAL_ERROR")


def test_run_out_reads_the_parse_counts() -> None:
    r = run(
        "succeeded",
        {"outcome": "ingested", "parse": {"rows": 7, "datasets": 1}, "retry_of": str(uuid.uuid4())},
    )
    out = _run_out(r, upload(r, status="ingested"))
    assert (out.rows, out.datasets, out.outcome, out.filename) == (7, 1, "ingested", "stock.csv")
    assert out.retry_of is not None and out.retryable is False
    bare = _run_out(run("queued"), None)
    assert bare.rows is None and bare.upload_id is None and bare.filename is None


def test_an_api_syncs_run_counts_its_records_and_lists_its_streams() -> None:
    """P4-T9a: S-08 and S-09 for API sources: the records landed are the run's rows; each stream's counts by name."""
    stats = {
        "connector": "razorpay/1.0.0",
        "batch_id": str(uuid.uuid4()),
        "datasets": 3,
        "records": 12,
        "streams": {
            "payments": {
                "status": "read",
                "pages": 2,
                "records": 12,
                "tables": 1,
                "reason": None,
                "logs": {},
            },
            "customers": {
                "status": "failed",
                "pages": 0,
                "records": 0,
                "tables": 0,
                "reason": "rate_limited",
            },
            "orders": {"status": "empty", "logs": {"skipped_record": 2}},
            "broken": "not a stream",
        },
    }
    out = _run_out(run("partial", stats), None)
    assert (out.rows, out.datasets, out.filename) == (12, 3, None)
    found = [(s.name, s.status, s.pages, s.records, s.tables, s.reason, s.logs) for s in _streams(stats)]
    assert found == [
        ("customers", "failed", 0, 0, 0, "rate_limited", {}),
        ("orders", "empty", 0, 0, 0, None, {"skipped_record": 2}),
        ("payments", "read", 2, 12, 1, None, {}),
    ]
    assert _streams({}) == [] and _streams({"streams": []}) == []


def test_a_sync_that_hands_files_over_counts_no_rows_of_its_own() -> None:
    """A drive's and a paired machine's (ADR-0147, ADR-0164): ``records`` are files there, and each file's rows are
    those of the run that reads it."""
    stats = {
        "connector": "tally/1.0.0",
        "records": 1,
        "files": 1,
        "bridge": {"job_id": str(uuid.uuid4()), "pieces": 14, "bytes": 52_000},
        "streams": {"tally": {"status": "read", "pages": 14, "records": 1, "tables": 0, "logs": {}}},
    }
    synced = run("succeeded", stats)
    out = _run_out(synced, None)
    assert (out.rows, out.datasets) == (None, None)
    detail = _detail(synced, None, Source(name="Acme", channel="bridge", config={"adapter": "tally"}))
    assert (detail.files, detail.size) == (1, 52_000)
    assert detail.bridge is not None and detail.bridge.model_dump() == {
        "adapter": "tally",
        "seen_before": None,
        "still_changing": None,
        "too_large": None,
    }
    left = {"seen_before": 40, "still_changing": 1, "too_large": 0}
    folder = Source(name="Exports", channel="bridge", config={"adapter": "files"})
    said = _detail(run("succeeded", {**stats, "bridge": {"left": left}}), None, folder).bridge
    assert said is not None and said.model_dump() == {"adapter": "files", **left}
    app = _detail(run("succeeded", {"records": 3}), None, Source(name="Shop", channel="api"))
    assert (app.files, app.size, app.rows, app.bridge) == (None, None, 3, None)


def test_source_patch() -> None:
    assert SourcePatch(name="  Shop \t files ").name == "Shop files"
    assert SourcePatch(status="paused").status == "paused"
    for bad in (
        {},
        {"name": "   "},
        {"name": "x" * 121},
        {"status": "error"},
        {"status": "deleted"},
        {"x": 1},
    ):
        with pytest.raises(ValidationError):
            SourcePatch.model_validate(bad)


def test_source_patch_for_api_sources() -> None:
    assert SourcePatch(status="paused").configures is False
    assert SourcePatch(settings={}).configures is True
    assert SourcePatch(streams=[]).configures is True
    assert SourcePatch(credentials={"api_key": "k"}).configures is True
    for bad in (
        {"settings": None, "streams": None, "credentials": None},
        {"streams": ["x" * 65]},
        {"streams": [""]},
        {"credentials": {f"f{i}": "v" for i in range(33)}},
        {"credentials": "key"},
    ):
        with pytest.raises(ValidationError):
            SourcePatch.model_validate(bad)


def test_api_source_body() -> None:
    body = ApiSourceIn.model_validate(
        {
            "channel": "api",
            "connector": "shop",
            "name": "  My \n shop ",
            "auth_type": "api_key",
            "credentials": {},
        }
    )
    assert body.name == "My shop" and body.settings == {} and body.streams == []
    good = {"channel": "api", "connector": "shop", "name": "Shop", "auth_type": "api_key", "credentials": {}}
    for over in (
        {"channel": "upload"},
        {"connector": "S"},
        {"connector": "1shop"},
        {"name": " "},
        {"auth_type": ""},
        {"credentials": None},
        {"streams": ["a"] * 101},
        {"other": 1},
    ):
        with pytest.raises(ValidationError):
            ApiSourceIn.model_validate(good | over)
    # An OAuth source sends none (ADR-0122): an empty set, which the spec's checks judge.
    assert ApiSourceIn.model_validate({k: v for k, v in good.items() if k != "credentials"}).credentials == {}
    schema = ApiSourceIn.model_json_schema()
    assert schema["properties"]["credentials"]["writeOnly"] is True


SPEC: dict[str, Any] = {
    "connector_spec_version": "1.0",
    "connector": "shop",
    "version": "1.0.0",
    "auth": [
        {"type": "api_key", "fields": [{"name": "api_key", "title": "API key", "secret": True}]},
        {"type": "oauth2", "provider": "shop"},
    ],
    "config_schema": {
        "type": "object",
        "properties": {"start_date": {"type": "string", "title": "From", "format": "date"}},
        "additionalProperties": False,
    },
    "streams": [
        {"name": "orders", "title": "Orders", "primary_key": ["id"], "cursor_field": None, "default": True},
        {
            "name": "refunds",
            "title": "Refunds",
            "primary_key": ["id"],
            "cursor_field": None,
            "default": False,
        },
    ],
    "rate_limit": {"strategy": "fixed", "default_rps": 1, "scope": "credential"},
}


def test_config_problems() -> None:
    spec = cast(ConnectorSpec, SPEC)
    assert config_problems(spec, "api_key", {"start_date": "2026-01-01"}, ["refunds", "orders"]) == []
    assert config_problems(spec, "oauth2", {}, []) == []  # its sign-in comes afterwards (ADR-0122)
    assert config_problems(spec, "basic", {}, []) == ["/auth_type: not one of the connector's auths"]
    no_oauth = cast(ConnectorSpec, SPEC | {"auth": SPEC["auth"][:1]})
    assert config_problems(no_oauth, "oauth2", {}, []) == ["/auth_type: not one of the connector's auths"]
    assert config_problems(spec, "api_key", {"start_date": "x", "y": 1}, ["orders", "nope", "orders"]) == [
        "/settings: additionalProperties",
        "/settings/start_date: format",
        "/streams/1: not one of the connector's streams",
        "/streams: a stream named twice",
    ]
    assert config_problems(spec, "api_key", {"start_date": "é" * 9000}, []) == [
        "/settings: larger than 16384 bytes"
    ]
    assert credential_problems(spec, "api_key", {"api_key": "k"}) == []
    assert credential_problems(spec, "api_key", {}) == ["/credentials/api_key: required"]
    assert credential_problems(spec, "oauth2", None) == []
    for sent in ({"api_key": "k"}, {}):  # nothing typed is not a sign-in to store either
        assert credential_problems(spec, "oauth2", sent) == [
            "/credentials: an OAuth source signs in at the vendor, never with fields"
        ]
    assert credential_problems(no_oauth, "oauth2", {"api_key": "k"}) == []  # config_problems says it
    assert credential_problems(spec, "basic", {"user": "k"}) == []  # config_problems says it


def test_the_transit_recipient_is_the_deployments() -> None:
    from control_api.testing import TRANSIT_PUBLIC
    from dcs_common.problem import ProblemError

    settings = SimpleNamespace(acquire_transit_public_key="")
    with pytest.raises(ProblemError) as caught:
        transit_recipient(settings)  # type: ignore[arg-type]
    assert caught.value.status == 503 and caught.value.slug == "api-sources-unavailable"
    key = transit_recipient(SimpleNamespace(acquire_transit_public_key=TRANSIT_PUBLIC))  # type: ignore[arg-type]
    assert key.curve.name == "secp384r1"


def test_api_view_holds_no_credential() -> None:
    source = Source(
        id=uuid.uuid4(),
        catalog_id="shop",
        channel="api",
        name="Shop",
        config={"auth_type": "api_key", "settings": {"start_date": "2026-01-01"}, "streams": ["orders"]},
    )
    at = datetime.now(UTC)
    view = api_view(source, {source.id: at})
    assert view.model_dump() == {
        "connector": "shop",
        "auth_type": "api_key",
        "settings": {"start_date": "2026-01-01"},
        "streams": ["orders"],
        "credential": True,
        "credential_updated_at": at,
        "webhook": None,
        "files": None,  # not a drive (ADR-0147)
    }
    bare = api_view(Source(id=uuid.uuid4(), channel="api", name="x", config={}), {})
    assert (bare.connector, bare.auth_type, bare.settings, bare.streams, bare.credential) == (
        "",
        "",
        {},
        [],
        False,
    )


def test_a_sources_webhook_url_is_shown_once_dcs_holds_its_secret() -> None:
    org_id, source_id = uuid.uuid4(), uuid.uuid4()
    source = Source(id=source_id, org_id=org_id, catalog_id="shop", channel="api", name="Shop", config={})
    at = datetime.now(UTC)
    assert api_view(source, {}, {}, "https://api.dcs.example").webhook is None
    view = api_view(source, {}, {source_id: at}, "https://api.dcs.example/")
    assert view.webhook is not None
    assert view.webhook.url == f"https://api.dcs.example/v1/hooks/shop/{org_id}/{source_id}"
    assert view.webhook.secret_at == at
    assert "secret" not in view.webhook.model_dump()  # only when it was made, never the value


def test_sync_body() -> None:
    assert SourceSyncIn().full_refresh == []
    assert SourceSyncIn(full_refresh=["orders"]).full_refresh == ["orders"]
    for bad in ({"full_refresh": "orders"}, {"full_refresh": [""]}, {"full_refresh": ["a"] * 201}, {"x": 1}):
        with pytest.raises(ValidationError):
            SourceSyncIn.model_validate(bad)


def test_connector_out_keeps_names_and_rules_only() -> None:
    version = ConnectorVersion(connector_id="shop", version="1.0.0", spec=SPEC, spec_sha256="ab" * 32)
    out = connector_out(version).model_dump()
    assert out["auth"] == [
        {
            "type": "api_key",
            "fields": [
                {"name": "api_key", "title": "API key", "secret": True, "pattern": None, "max_length": None}
            ],
            "help": None,
            "provider": None,
            "awaiting_approval": None,
        },
        {"type": "oauth2", "fields": [], "help": None, "provider": "shop", "awaiting_approval": None},
    ]
    waiting = connector_out(version, frozenset({"shop"})).model_dump()[
        "auth"
    ]  # the vendor's approval (ADR-0137)
    assert [a["awaiting_approval"] for a in waiting] == [None, True]
    assert out["streams"][1] == {
        "name": "refunds",
        "title": "Refunds",
        "description": None,
        "primary_key": ["id"],
        "cursor_field": None,
        "default": False,
    }
    assert (out["connector"], out["version"], out["config_schema"]) == (
        "shop",
        "1.0.0",
        SPEC["config_schema"],
    )
