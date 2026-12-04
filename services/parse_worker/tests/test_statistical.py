"""Statistical parser (P1-T4d, ADR-0023): SPSS, Stata, SAS and SAS transport files with their labels."""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from parse_worker.contracts import CORRUPT_FILE, TOO_MANY_COLUMNS, UNSUPPORTED_FORMAT, SniffResult
from parse_worker.formats import SOURCE_LOCATOR, ParseError, ParseSource, default_registry, statistical
from parse_worker.formats.statistical import StatisticalParser, value_text
from parse_worker.sniff import BytesSource, extension_of, sniff
from parse_worker.testing import snapshot

CORPUS = Path(__file__).parent / "corpus" / "statistical"
INPUTS = {".sav", ".zsav", ".dta", ".sas7bdat", ".xpt"}
NL = "\n"


def parse_file(
    name: str, fmt: str, tmp_path: Path, parser: StatisticalParser | None = None
) -> list[dict[str, Any]]:
    local = tmp_path / "input"
    shutil.copyfile(CORPUS / name, local)
    return snapshot((parser or StatisticalParser()).parse(ParseSource(local, SniffResult(fmt, "x"))))


def by_name(tables: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {t["name"]: t for t in tables}


def test_spss_values_variables_and_labels(tmp_path: Path) -> None:
    tables = by_name(parse_file("survey.sav", "sav", tmp_path))
    assert list(tables) == ["data", "variables", "value labels"]
    data = tables["data"]
    assert data["locator"] == {"label": "Household survey 2026"}
    assert data["columns"] == ["resp_id", "gender", "age", "income", "city", "interviewed"]
    assert data["source_types"] == ["F8.2", "F8.2", "F8.2", "F8.2", "A5", "DATE11"]
    assert [list(r.values()) for r in data["rows"]] == [
        ["101", "1", "34", "55000.5", "Pune", "2026-03-01", "row=1"],
        ["102", "2", "99", "98", "Kochi", "2026-03-02", "row=2"],  # user-missing values stay values
        ["103", "2", "51", None, None, None, "row=3"],  # an empty string is null
        ["104", None, "28", "10000000", "Delhi", "2026-03-04", "row=4"],
    ]
    variables = {r["name"]: r for r in tables["variables"]["rows"]}
    assert variables["gender"] == {
        "name": "gender",
        "label": "Gender of respondent",
        "type": "double",
        "format": "F8.2",
        "measure": "nominal",
        "value_labels": "labels0",
        "missing_values": None,
        SOURCE_LOCATOR: "variable=gender",
    }
    assert variables["age"]["missing_values"] == "99" and variables["income"]["missing_values"] == "90 to 99"
    assert variables["resp_id"]["measure"] is None  # "unknown"
    labels = [(r["variable"], r["value"], r["label"]) for r in tables["value labels"]["rows"]]
    assert labels == [
        ("gender", "1", "Male"),
        ("gender", "2", "Female"),
        ("gender", "9", "No answer"),
        ("age", "99", "Refused"),
    ]
    assert tables["value labels"]["rows"][0][SOURCE_LOCATOR] == "variable=gender,value=1"


def test_stata_and_sas_special_missing_values(tmp_path: Path) -> None:
    stata = by_name(parse_file("missing_test.dta", "dta", tmp_path))
    assert list(stata["data"]["rows"][0].values())[:9] == [
        ".a",
        ".b",
        ".c",
        ".x",
        ".y",
        ".z",
        None,
        None,
        "1",
    ]
    assert [(r["value"], r["label"]) for r in stata["value labels"]["rows"]] == [(".a", "missing")]
    sas = by_name(parse_file("missing_test.sas7bdat", "sas7bdat", tmp_path))
    assert list(sas["data"]["rows"][0].values())[:9] == [".A", ".B", ".C", ".X", ".Y", ".Z", "._", None, "1"]
    assert sas["data"]["locator"] == {"member": "MISSING_TEST"}
    assert "value labels" not in sas  # SAS keeps labels in a catalog file that does not arrive with the data
    assert all(r["value_labels"] is None for r in sas["variables"]["rows"])  # BEST12. is a format, not labels


def test_sas_dates_times_and_transport_files(tmp_path: Path) -> None:
    sas = by_name(parse_file("sample.sas7bdat", "sas7bdat", tmp_path))
    first = sas["data"]["rows"][0]
    assert (first["mydate"], first["dtime"], first["mytime"], first["mynum"]) == (
        "2018-05-06",
        "2018-05-06T10:10:10",
        "10:10:10",
        "1.1",
    )
    xpt = by_name(parse_file("dates_xpt_v8.xpt", "xpt", tmp_path))
    assert xpt["data"]["locator"] == {"member": "DATES", "label": "dataset label for the dates test dataset"}
    assert xpt["data"]["rows"][0]["dt"] == "1959-12-30T23:59:59"


@pytest.mark.parametrize(
    ("value", "numeric", "text"),
    [
        (None, True, None),
        (1.0, True, "1"),
        (0.1, True, "0.1"),
        (1e20, True, "1e+20"),
        ("a", True, ".a"),
        ("_", True, "._"),
        ("", False, None),
        (" x ", False, " x "),
        (dt.date(2026, 1, 2), True, "2026-01-02"),
        (dt.datetime(2026, 1, 2, 3, 4, 5), True, "2026-01-02T03:04:05"),  # noqa: DTZ001
        (dt.time(3, 4), True, "03:04:00"),
    ],
)
def test_value_text(value: Any, numeric: bool, text: str | None) -> None:
    assert value_text(value, numeric=numeric) == text


def test_big_files_are_read_in_chunks_with_continuous_row_numbers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole = parse_file("dates_xpt_v8.xpt", "xpt", tmp_path)[0]["rows"]
    monkeypatch.setattr(statistical, "CELLS_PER_CHUNK", 1)
    monkeypatch.setattr(statistical, "MIN_CHUNK_ROWS", 4)
    chunked = parse_file("dates_xpt_v8.xpt", "xpt", tmp_path)[0]["rows"]
    assert chunked == whole and len(whole) == 19
    assert [r[SOURCE_LOCATOR] for r in chunked] == [f"row={i}" for i in range(1, 20)]


def test_a_wrong_declared_encoding_falls_back_to_windows_1252(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pyreadstat

    real = pyreadstat.read_sav
    calls: list[dict[str, Any]] = []

    def read_sav(path: str, **kwargs: Any) -> Any:
        calls.append(dict(kwargs))
        if "encoding" not in kwargs:
            raise pyreadstat.ReadstatError("Unable to convert string to the requested encoding")
        kwargs.pop("encoding")
        return real(path, **kwargs)

    monkeypatch.setattr(pyreadstat, "read_sav", read_sav)
    data = parse_file("sample.zsav", "sav", tmp_path)[0]
    assert data["warnings"] == ["text is not in the encoding the file declares; it was read as Windows-1252"]
    assert calls[1]["encoding"] == "WINDOWS-1252" and len(data["rows"]) == 5


def test_broken_files_fail_without_quoting_them(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local = tmp_path / "input"
    local.write_bytes((CORPUS / "survey.sav").read_bytes()[:300])
    with pytest.raises(ParseError) as caught:
        list(StatisticalParser().parse(ParseSource(local, SniffResult("sav", "x"))))
    assert caught.value.reason == CORRUPT_FILE and "Pune" not in caught.value.detail

    import pyreadstat

    def always_fails(path: str, **kwargs: Any) -> Any:
        raise pyreadstat.ReadstatError("bad encoding everywhere")

    monkeypatch.setattr(pyreadstat, "read_dta", always_fails)
    with pytest.raises(ParseError) as caught:
        parse_file("survey.dta", "dta", tmp_path)
    assert caught.value.detail == "the Stata file cannot be read (ReadstatError)"

    real = pyreadstat.read_xport

    def rows_fail(path: str, **kwargs: Any) -> Any:
        if kwargs.get("metadataonly"):
            return real(path, **kwargs)
        raise pyreadstat.ReadstatError("row 3: value SECRET")

    monkeypatch.setattr(pyreadstat, "read_xport", rows_fail)
    with pytest.raises(ParseError) as caught:
        parse_file("dates_xpt_v8.xpt", "xpt", tmp_path)
    assert caught.value.reason == CORRUPT_FILE and "SECRET" not in caught.value.detail


def test_limits_and_unknown_formats(tmp_path: Path) -> None:
    with pytest.raises(ParseError) as caught:
        parse_file("survey.sav", "sav", tmp_path, StatisticalParser(max_columns=3))
    assert caught.value.reason == TOO_MANY_COLUMNS
    with pytest.raises(ParseError) as caught:
        parse_file("survey.sav", "por", tmp_path)
    assert caught.value.reason == UNSUPPORTED_FORMAT
    assert StatisticalParser().detect(SniffResult("csv", "text/csv")) == 0.0


# ------------------------------------------------------------------------------------------------ golden corpus
@pytest.mark.parametrize(
    "path", sorted(p for p in CORPUS.iterdir() if p.suffix in INPUTS), ids=lambda p: p.name
)
def test_corpus_snapshots(path: Path, tmp_path: Path) -> None:
    """Sniff, route and parse each corpus file; compare with ``<file>.json``. ``DCS_UPDATE_GOLDEN=1`` rewrites
    the snapshots (review the diff: it is the parser's behaviour)."""
    data = path.read_bytes()
    sniffed = sniff(BytesSource(data), extension_of(path.name))
    parser = default_registry().choose(sniffed)
    assert parser is not None and parser.name == "statistical"
    local = tmp_path / "input"
    shutil.copyfile(path, local)
    got = snapshot(parser.parse(ParseSource(local, sniffed)))
    golden = path.with_name(path.name + ".json")
    if os.environ.get("DCS_UPDATE_GOLDEN"):
        golden.write_text(json.dumps(got, ensure_ascii=False, indent=2) + NL, encoding="utf-8", newline=NL)
    assert got == json.loads(golden.read_text(encoding="utf-8"))
