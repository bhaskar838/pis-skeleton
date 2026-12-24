"""Unit tests for the ingest worker (no Docker): landing helpers, worker wiring, the file manifest builder."""

from __future__ import annotations

import io
from typing import Any

import pytest

from parse_worker.landing import landing_key, read_exact


class TrickleBody:
    """A streaming body that returns at most ``step`` bytes per read, like a slow socket."""

    def __init__(self, data: bytes, step: int) -> None:
        self._buf = io.BytesIO(data)
        self._step = step

    def read(self, amt: int) -> bytes:
        return self._buf.read(min(amt, self._step))


def test_read_exact_fills_whole_parts_from_short_reads() -> None:
    body = TrickleBody(b"abcdefghij", step=3)
    assert read_exact(body, 4) == b"abcd"
    assert read_exact(body, 4) == b"efgh"
    assert read_exact(body, 4) == b"ij"
    assert read_exact(body, 4) == b""


def test_landing_keys_hold_ids_only() -> None:
    key = landing_key("t_abcdefghij", "src-1", "up-1")
    assert key == "tenants/t_abcdefghij/landing/src-1/up-1"


def test_worker_registers_every_ingest_activity_and_workflow() -> None:
    from temporalio import activity

    from control_api.settings import ControlSettings
    from parse_worker.worker import build_activities
    from parse_worker.workflows.ingest import WORKFLOWS

    # Builds clients and connects to nothing; explicit keys keep boto3 away from any local AWS profile.
    settings = ControlSettings(env="ci", s3_access_key="unit", s3_secret_key="unit")
    acts = build_activities(settings)
    names = sorted(activity._Definition.must_from_callable(a).name for a in acts)
    assert names == [
        "ingest.archive",
        "ingest.begin",
        "ingest.finish",
        "ingest.land",
        "ingest.manifest",
        "ingest.parse",
        "ingest.route",
        "ingest.scan",
        "ingest.sniff",
        "ingest.stuck_uploads",
        "ingest.sweep_stale_uploads",
    ]
    assert [w.__temporal_workflow_definition.name for w in WORKFLOWS] == [  # type: ignore[attr-defined]
        "IngestFileWorkflow",
        "IngestSweepWorkflow",
    ]


async def test_route_gives_empty_encrypted_and_corrupt_files_their_own_reasons() -> None:

    from dcs_contracts.workflows import IngestFileInput
    from parse_worker.contracts import RouteInput, RouteResult, SniffResult
    from parse_worker.pipeline import PipelineActivities

    db: Any = None  # routing reads nothing from the database
    pipe = PipelineActivities(db)
    inp = IngestFileInput("up", "org", "t_abcdefghij", "src", "run")

    async def reason(fmt: str, *flags: str) -> str | None:
        result: RouteResult = await pipe.route(
            RouteInput(inp, SniffResult(fmt, "x", None, None, list(flags)))
        )
        assert result.parser is None
        return result.reason

    assert await reason("empty") == "EMPTY_FILE"
    assert await reason("xlsx", "encrypted") == "ENCRYPTED_FILE"
    assert await reason("zip", "corrupt") == "CORRUPT_FILE"
    assert await reason("media") == "UNSUPPORTED_FORMAT"  # no parser claims audio or video
    images = await pipe.route(RouteInput(inp, SniffResult("heic", "image/heic", ".heic")))
    assert images == RouteResult("images", queue="parse-docs")  # OCR, in the parse-docs sandbox (ADR-0030)
    # a flag wins over a parser that would claim the format
    assert await reason("text", "corrupt") == "CORRUPT_FILE"
    routed = await pipe.route(RouteInput(inp, SniffResult("text", "text/plain", ".csv")))
    assert routed == RouteResult("delimited")
    for fmt in ("xlsx", "xlsb", "xls", "ods"):
        assert await pipe.route(RouteInput(inp, SniffResult(fmt, "x", None))) == RouteResult("spreadsheet")
    assert await reason("numbers") == "UNSUPPORTED_FORMAT"  # P1-Q6: Apple Numbers goes to the concierge


async def test_route_picks_the_registered_parser_unless_the_file_is_unreadable() -> None:

    from dcs_contracts.workflows import IngestFileInput
    from parse_worker.contracts import RouteInput, RouteResult, SniffResult
    from parse_worker.formats import Registry
    from parse_worker.pipeline import PipelineActivities
    from parse_worker.testing import FakeParser

    db: Any = None
    pipe = PipelineActivities(db, registry=Registry([FakeParser(name="sheets", formats=frozenset({"xlsx"}))]))
    inp = IngestFileInput("up", "org", "t_abcdefghij", "src", "run")

    async def route(fmt: str, *flags: str) -> RouteResult:
        out: RouteResult = await pipe.route(
            RouteInput(inp, SniffResult(fmt, "x", ".xlsx", None, list(flags)))
        )
        return out

    assert await route("xlsx") == RouteResult(parser="sheets")
    assert await route("xlsx", "macros") == RouteResult(parser="sheets")  # macros are never run, only read
    assert await route("xlsx", "encrypted") == RouteResult(parser=None, reason="ENCRYPTED_FILE")
    assert await route("xlsx", "corrupt") == RouteResult(parser=None, reason="CORRUPT_FILE")
    assert await route("ods") == RouteResult(parser=None, reason="UNSUPPORTED_FORMAT")


class PanelStub:
    """The two panel values the ingest worker reads as lists (ADR-0040)."""

    def __init__(self, off: list[str] | None = None, ocr: list[str] | None = None) -> None:
        self.values = {"wheels.parsers_off": off or [], "wheels.ocr_languages": ocr or ["eng", "hin"]}
        self.reads: list[str] = []

    async def get_list(self, key: str) -> list[str]:
        self.reads.append(key)
        return list(self.values[key])


def test_switched_off_families_quarantine_with_no_fallback() -> None:
    from parse_worker.contracts import RouteResult, SniffResult
    from parse_worker.formats import default_registry
    from parse_worker.pipeline import route_decision

    registry = default_registry()

    def route(fmt: str, *off: str, flags: tuple[str, ...] = ()) -> RouteResult:
        return route_decision(SniffResult(fmt, "x", None, None, list(flags)), registry, frozenset(off))

    disabled = RouteResult(parser=None, reason="PARSER_DISABLED")
    assert route("text") == RouteResult("delimited")
    assert route("text", "delimited") == disabled  # not handed to a more general parser
    assert route("text", "spreadsheet") == RouteResult("delimited")  # other families stay on
    assert route("pdf", "documents") == disabled
    assert route("heic", "images") == disabled
    # containers: e-mail files and archives are switched separately
    assert route("eml", "email") == disabled and route("pst", "email") == disabled
    assert route("eml", "archive") == RouteResult("archive")
    assert route("zip", "archive") == disabled and route("zip", "email") == RouteResult("archive")
    # what the file is wins over the switch: an empty or encrypted file says so
    assert route("empty", "delimited") == RouteResult(parser=None, reason="EMPTY_FILE")
    assert route("xlsx", "spreadsheet", flags=("encrypted",)) == RouteResult(None, "ENCRYPTED_FILE")
    assert route("media", "delimited") == RouteResult(parser=None, reason="UNSUPPORTED_FORMAT")


def test_the_panel_offers_every_parser_family() -> None:
    """``wheels.parsers_off`` choices are the registry's parsers plus the archive step: nothing to switch is missing
    and nothing listed is unknown."""
    from control_api.config.catalog import PARSER_FAMILIES, SETTINGS_BY_KEY
    from parse_worker.contracts import ARCHIVE
    from parse_worker.formats import default_registry
    from parse_worker.formats.email import MAIL_PARSER

    assert set(PARSER_FAMILIES) == set(default_registry().names) | {ARCHIVE}
    assert MAIL_PARSER in PARSER_FAMILIES
    assert SETTINGS_BY_KEY["wheels.parsers_off"].choices == PARSER_FAMILIES


async def test_route_reads_the_switches_from_the_panel() -> None:
    from dcs_contracts.workflows import IngestFileInput
    from parse_worker.contracts import RouteInput, RouteResult, SniffResult
    from parse_worker.pipeline import PipelineActivities, parsers_off

    panel = PanelStub(off=["spreadsheet"])
    db: Any = None
    pipe = PipelineActivities(db, config=panel)  # type: ignore[arg-type]
    inp = IngestFileInput("up", "org", "t_abcdefghij", "src", "run")
    xlsx = await pipe.route(RouteInput(inp, SniffResult("xlsx", "x", ".xlsx")))
    assert xlsx == RouteResult(parser=None, reason="PARSER_DISABLED")
    assert await pipe.route(RouteInput(inp, SniffResult("text", "text/plain", ".csv"))) == RouteResult(
        "delimited"
    )
    assert panel.reads == ["wheels.parsers_off", "wheels.parsers_off"]  # read per file: a switch acts at once
    assert await parsers_off(None) == frozenset()


async def test_ocr_languages_go_to_the_ocr_parsers_only() -> None:
    from parse_worker.parsing import ocr_languages

    panel = PanelStub(ocr=["hin"])
    assert await ocr_languages(panel, "documents") == ["hin"]  # type: ignore[arg-type]
    assert await ocr_languages(panel, "images") == ["hin"]  # type: ignore[arg-type]
    assert await ocr_languages(panel, "spreadsheet") == []  # type: ignore[arg-type]
    assert panel.reads == ["wheels.ocr_languages", "wheels.ocr_languages"]


async def test_schedules_survive_a_worker_restart() -> None:

    import pytest
    from temporalio.client import ScheduleAlreadyRunningError
    from temporalio.service import RPCError, RPCStatusCode

    from parse_worker.worker import ensure_schedules

    class FakeClient:
        def __init__(self, error: Exception | None) -> None:
            self.error, self.created = error, 0

        async def create_schedule(self, *args: Any, **kwargs: Any) -> None:
            self.created += 1
            if self.error is not None:
                raise self.error

    first: Any = FakeClient(None)
    await ensure_schedules(first)
    assert first.created == 1
    await ensure_schedules(FakeClient(ScheduleAlreadyRunningError()))  # type: ignore[arg-type]  # second start
    await ensure_schedules(FakeClient(RPCError("schedule already exists", RPCStatusCode.ALREADY_EXISTS, b"")))  # type: ignore[arg-type]
    with pytest.raises(RPCError):
        await ensure_schedules(FakeClient(RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b"")))  # type: ignore[arg-type]


# ------------------------------------------------------------------------------------- manifest (P1-T10)
def _report(*parsers: str, report_parser: str = "spreadsheet") -> Any:
    from parse_worker.bronze_store import ParseReport, StoredDataset
    from parse_worker.formats.bronze import BronzeDataset, BronzePart

    digest = "sha256:" + "0" * 64
    items = []
    for n, parser in enumerate(parsers, start=1):
        ds = BronzeDataset(
            dataset=f"t{n:03d}_jan",
            name="Jan",
            locator={"sheet": "Jan", "range": "A1:B3", "table": n},
            columns=["a", "b"],
            original_columns=["A", None],
            row_count=2,
            parts=[BronzePart("part-00000.parquet", 2, 100, "0" * 64)],
            schema_hash=digest,
            checksum=digest,
            parser=parser,
            warnings=["merged header"],
        )
        items.append(
            StoredDataset(ds, f"s3://dcs-data/tenants/t_k3x9a0b2c4/bronze/s/t{n:03d}_jan/batch=b/", 0)
        )
    return ParseReport("0193f0e2-7a1c-7c3e-9a51-2b6f1d9e4a11", "u-1", report_parser, items)


def test_the_file_manifest_satisfies_the_contract() -> None:
    from datetime import UTC, datetime

    from dcs_contracts.manifest import validate_manifest
    from dcs_contracts.workflows import IngestFileInput
    from parse_worker.manifest import ReceivedFile, file_manifest

    up = IngestFileInput("u-1", "o-1", "t_k3x9a0b2c4", "src-1", "0193f0e2-7a1c-7c3e-9a51-2b6f1d9e4a11")
    received = ReceivedFile(
        "सदस्य.xlsx",
        "f" * 64,
        "s3://dcs-data/tenants/t_k3x9a0b2c4/landing/src-1/u-1",
        datetime(2026, 12, 3, tzinfo=UTC),
        "0193f0e2-7a1c-7c3e-9a51-2b6f1d9e4a99",
    )
    doc = validate_manifest(
        file_manifest(up, _report("spreadsheet/2", "spreadsheet/2"), received, "wf:ingest:t:u")
    )
    assert doc["extracted_at"] == "2026-12-03T00:00:00Z"
    assert doc.get("consent_record_id") == "0193f0e2-7a1c-7c3e-9a51-2b6f1d9e4a99"
    assert doc.get("connector") == {"id": "spreadsheet", "version": "2"}
    assert [s["stream"] for s in doc["streams"]] == ["t001_jan", "t002_jan"]
    locator = {"sheet": "Jan", "range": "A1:B3", "table": 2, "file": "सदस्य.xlsx"}
    assert doc["streams"][1].get("source_locator") == locator
    assert doc["streams"][0]["checksums"] == {"bronze": "sha256:" + "0" * 64, "landing": "sha256:" + "f" * 64}
    assert doc["streams"][0]["warnings"] == ["merged header"]


def test_what_a_paired_machine_sent_says_so_and_names_its_keys() -> None:
    from dataclasses import replace
    from datetime import UTC, datetime

    from dcs_contracts.manifest import validate_manifest
    from dcs_contracts.workflows import IngestFileInput
    from parse_worker.manifest import ReceivedFile, file_manifest

    up = IngestFileInput("u-1", "o-1", "t_k3x9a0b2c4", "src-1", "0193f0e2-7a1c-7c3e-9a51-2b6f1d9e4a11")
    landing = "s3://dcs-data/x/landing/src-1/u-1"
    received = ReceivedFile("tally.zip", "f" * 64, landing, datetime(2026, 12, 4, tzinfo=UTC), bridge=True)
    report = _report("tally/1", "tally/1", report_parser="tally")
    keyed, unkeyed = report.datasets
    keyed = replace(keyed, dataset=replace(keyed.dataset, dataset="vouchers", key=["A"]))
    doc = validate_manifest(file_manifest(up, replace(report, datasets=[keyed, unkeyed]), received, "wf:x"))
    assert (doc["channel"], doc.get("connector")) == ("BRIDGE", {"id": "tally", "version": "1"})
    assert [s.get("primary_key") for s in doc["streams"]] == [["A"], None]


@pytest.mark.parametrize(
    ("parsers", "report_parser"),
    [
        (("spreadsheet/1", "delimited/1"), "spreadsheet"),  # two parsers in one parse
        (("delimited/1",), "spreadsheet"),  # not the report's parser
        (("spreadsheet",), "spreadsheet"),  # no version
    ],
)
def test_a_report_naming_another_parser_is_refused(parsers: tuple[str, ...], report_parser: str) -> None:
    from parse_worker.bronze_store import BronzeOutputError
    from parse_worker.manifest import connector_of

    with pytest.raises(BronzeOutputError):
        connector_of(_report(*parsers, report_parser=report_parser))


def _archive_report(*members: str | None) -> Any:
    from dataclasses import replace

    parsers = ["delimited/1" if n % 2 else "spreadsheet/2" for n in range(len(members))]
    report = _report(*parsers, report_parser="archive")
    items = [replace(item, archive_member=m) for item, m in zip(report.datasets, members, strict=True)]
    return replace(report, datasets=items, archive={"version": "1", "members": []})


def test_an_archive_manifest_names_the_archive_step_and_each_member() -> None:
    from datetime import UTC, datetime

    from dcs_contracts.manifest import validate_manifest
    from dcs_contracts.workflows import IngestFileInput
    from parse_worker.manifest import LOCATOR_MAX, ReceivedFile, file_manifest

    up = IngestFileInput("u-1", "o-1", "t_k3x9a0b2c4", "src-1", "0193f0e2-7a1c-7c3e-9a51-2b6f1d9e4a11")
    landing = "s3://dcs-data/x/landing/src-1/u-1"
    received = ReceivedFile("bundle.zip", "f" * 64, landing, datetime(2026, 12, 4, tzinfo=UTC))
    deep = "!/".join(["d" * 900] * 3) + "!/sales.csv"
    report = _archive_report("data/sales.csv", "inner.zip!/books/q1.xlsx", deep)
    doc = validate_manifest(file_manifest(up, report, received, "wf:ingest:t:u"))
    assert doc.get("connector") == {"id": "archive", "version": "1"}
    locators = [s.get("source_locator") or {} for s in doc["streams"]]
    assert [loc["archive_member"] for loc in locators[:2]] == ["data/sales.csv", "inner.zip!/books/q1.xlsx"]
    assert all(loc["file"] == "bundle.zip" for loc in locators)
    shortened = str(locators[2]["archive_member"])
    assert len(shortened) == LOCATOR_MAX and shortened.startswith("…") and shortened.endswith("!/sales.csv")


def test_an_archive_dataset_without_its_member_is_refused() -> None:
    from parse_worker.bronze_store import BronzeOutputError
    from parse_worker.manifest import connector_of

    with pytest.raises(BronzeOutputError):
        connector_of(_archive_report("a.csv", None))


ROOT = {"format": "eml", "parser": "email", "datasets": 1, "reason": None}


def test_an_email_files_own_messages_table_is_the_one_dataset_without_a_member() -> None:
    from dataclasses import replace

    from parse_worker.manifest import connector_of

    report = _archive_report(None, "sales.csv")
    assert connector_of(replace(report, archive={**report.archive, "root": ROOT})) == {
        "id": "archive",
        "version": "1",
    }


@pytest.mark.parametrize(
    ("members", "root"),
    [
        ((None, None), ROOT),  # the root gave one table, not two
        (("a.csv",), {**ROOT, "datasets": True}),  # a count that is not a number
        (("a.csv",), {**ROOT, "extra": 1}),
        (("a.csv",), {**ROOT, "reason": 7}),
        (("a.csv",), "root"),
    ],
)
def test_a_malformed_root_section_is_refused(members: tuple[str | None, ...], root: Any) -> None:
    from dataclasses import replace

    from parse_worker.bronze_store import BronzeOutputError
    from parse_worker.manifest import connector_of

    report = _archive_report(*members)
    with pytest.raises(BronzeOutputError):
        connector_of(replace(report, archive={**report.archive, "root": root}))


class _FakeS3:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def get_object(self, **_: Any) -> dict[str, Any]:
        return {"Body": io.BytesIO(self.body)}


def test_the_parse_report_keeps_archive_members_and_the_member_list(monkeypatch: pytest.MonkeyPatch) -> None:
    from parse_worker import bronze_store
    from parse_worker.bronze_store import BronzeOutputError, parse_report, read_report
    from parse_worker.formats.bronze import BronzeDataset, BronzePart

    def described(doc: dict[str, Any]) -> BronzeDataset:  # descriptions are checked in test_bronze_store
        return BronzeDataset(**{**doc, "parts": [BronzePart(**part) for part in doc["parts"]]})

    monkeypatch.setattr(bronze_store, "dataset_from_dict", described)

    report = _archive_report("a.csv", "x.tar!/" + "n" * 5000)
    data = parse_report(report.batch_id, report.upload_id, "archive", report.datasets, report.archive)
    assert parse_report(report.batch_id, report.upload_id, "archive", report.datasets, report.archive) == data
    back = read_report(_FakeS3(data), "b", "k")  # type: ignore[arg-type]
    assert [d.archive_member for d in back.datasets] == ["a.csv", "x.tar!/" + "n" * 5000]
    assert (back.parser, back.archive) == ("archive", {"version": "1", "members": []})
    plain = _report("delimited/1", report_parser="delimited")
    data = parse_report(plain.batch_id, plain.upload_id, "delimited", plain.datasets)
    assert b"archive" not in data  # reports of single files are unchanged
    assert read_report(_FakeS3(data), "b", "k").archive is None  # type: ignore[arg-type]
    for bad in (b'"archive_member": ""', b'"archive_member": 7'):
        broken = data.replace(b'"bronze_uri"', bad + b', "bronze_uri"', 1)
        with pytest.raises(BronzeOutputError):
            read_report(_FakeS3(broken), "b", "k")  # type: ignore[arg-type]


# ------------------------------------------------------------------------------------- concierge (P1-T8b)
@pytest.mark.parametrize(
    ("outcome", "reason", "stats", "expected"),
    [
        ("quarantined", "UNSUPPORTED_FORMAT", {"sniff": {"format": "png"}}, {"png": 1}),
        ("quarantined", "UNSUPPORTED_FORMAT", {}, {"unknown": 1}),
        ("quarantined", "CORRUPT_FILE", {"sniff": {"format": "xlsx"}}, {}),
        (
            "ingested",
            None,
            {"sniff": {"format": "zip"}, "archive": {"unsupported": {"pdf": 2, "pst": 1}}},
            {"pdf": 2, "pst": 1},
        ),
        # every member unsupported: the archive's counts, not the archive's own format
        (
            "quarantined",
            "UNSUPPORTED_FORMAT",
            {"sniff": {"format": "zip"}, "archive": {"unsupported": {"pdf": 3}}},
            {"pdf": 3},
        ),
        # the archive itself cannot be read (no reader installed): the upload's own format
        (
            "quarantined",
            "UNSUPPORTED_FORMAT",
            {"sniff": {"format": "7z"}, "archive": {"unsupported": {}}},
            {"7z": 1},
        ),
        ("ingested", None, {"archive": {"unsupported": {"pdf": 0, "x": True, "y": "2"}}}, {}),
        ("failed", "INTERNAL_ERROR", {"sniff": {"format": "png"}}, {}),
    ],
)
def test_unsupported_files_are_found_in_the_upload_or_its_archive(
    outcome: Any, reason: str | None, stats: dict[str, Any], expected: dict[str, int]
) -> None:
    from dcs_contracts.workflows import IngestFileInput
    from parse_worker.concierge import unsupported_files
    from parse_worker.contracts import FinishInput

    up = IngestFileInput("u-1", "o-1", "t_k3x9a0b2c4", "src-1", "r-1")
    assert unsupported_files(FinishInput(up, outcome, reason, stats)) == expected


@pytest.mark.parametrize(
    ("outcome", "reason", "stats", "expected"),
    [
        (
            "quarantined",
            "DATABASE_TOO_LARGE",
            {"sniff": {"format": "mssql-bak"}},
            {"database_too_large": {"mssql-bak": 1}},
        ),
        # an archive with a backup too large and a file nobody reads: two kinds of case
        (
            "ingested",
            None,
            {"sniff": {"format": "zip"}, "archive": {"unsupported": {"pst": 1}, "too_large": {"bacpac": 2}}},
            {"unsupported_format": {"pst": 1}, "database_too_large": {"bacpac": 2}},
        ),
        # every member too large: the archive's counts, not the archive's own format
        (
            "quarantined",
            "DATABASE_TOO_LARGE",
            {"sniff": {"format": "zip"}, "archive": {"too_large": {"mssql-bak": 1}}},
            {"database_too_large": {"mssql-bak": 1}},
        ),
        # runs recorded before ``too_large``
        ("ingested", None, {"archive": {"unsupported": {}}}, {}),
        ("quarantined", "CORRUPT_FILE", {"sniff": {"format": "mssql-bak"}}, {}),
    ],
)
def test_concierge_work_is_found_by_kind(
    outcome: Any, reason: str | None, stats: dict[str, Any], expected: dict[str, dict[str, int]]
) -> None:
    from dcs_contracts.workflows import IngestFileInput
    from parse_worker.concierge import concierge_files
    from parse_worker.contracts import FinishInput

    up = IngestFileInput("u-1", "o-1", "t_k3x9a0b2c4", "src-1", "r-1")
    assert concierge_files(FinishInput(up, outcome, reason, stats)) == expected


def test_a_restore_worker_takes_its_queue_from_the_command_line() -> None:
    from parse_worker.restore_worker import queue_from

    assert queue_from(["restore_worker"]) == "restore"
    assert queue_from(["restore_worker", "restore-mssql"]) == "restore-mssql"
    with pytest.raises(SystemExit):
        queue_from(["restore_worker", "ingest"])


class FlakySandbox:
    """A sandbox client whose self-check fails ``down`` times (a restarting container), then answers."""

    def __init__(self, down: int, isolated: bool = True) -> None:
        self.down, self.isolated, self.asked = down, isolated, 0

    async def selfcheck(self) -> dict[str, Any]:
        from parse_worker.sandbox_client import SandboxError

        self.asked += 1
        if self.asked <= self.down:
            raise SandboxError("parse sandbox unreachable (ConnectionRefusedError)")
        return {"isolated": self.isolated}


async def test_a_restarting_sandbox_is_waited_for_and_an_absent_one_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The restore sandbox restarts after every job (ADR-0034): between two handed members it is waited for.
    from temporalio.exceptions import ApplicationError

    from parse_worker import parsing

    monkeypatch.setattr(parsing, "SANDBOX_POLL_S", 0.0)
    restarting = FlakySandbox(down=3)
    await parsing.ensure_isolated(restarting, True, wait_s=30)  # type: ignore[arg-type]
    assert restarting.asked == 4
    with pytest.raises(ApplicationError) as caught:
        await parsing.ensure_isolated(FlakySandbox(down=1), True)  # type: ignore[arg-type]
    assert caught.value.type == "SandboxUnavailable" and not caught.value.non_retryable
    with pytest.raises(ApplicationError) as caught:
        await parsing.ensure_isolated(FlakySandbox(down=1, isolated=False), True, wait_s=30)  # type: ignore[arg-type]
    assert caught.value.type == "SandboxNotIsolated" and caught.value.non_retryable
