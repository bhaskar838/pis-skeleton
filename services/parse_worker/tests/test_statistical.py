"""Statistical parser (P1-T4d, ADR-0023): SPSS, Stata, SAS and SAS transport files with their labels."""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import struct
from pathlib import Path
from typing import Any

import pytest

from parse_worker.contracts import CORRUPT_FILE, TOO_MANY_COLUMNS, UNSUPPORTED_FORMAT, SniffResult
from parse_worker.formats import SOURCE_LOCATOR, ParseError, ParseSource, default_registry, statistical
from parse_worker.formats.statistical import (
    LABELS_TABLE,
    SavLabels,
    StatisticalParser,
    sav_labels,
    value_text,
)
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


# ----------------------------------------------------------------------------------- the SPSS dictionary check
SPSS_FILES = sorted(
    [
        *CORPUS.glob("*.sav"),
        *CORPUS.glob("*.zsav"),
        *Path(__file__).parents[3].glob("fixtures/corpus/*/*.sav"),
    ]
)


@pytest.mark.parametrize("path", SPSS_FILES, ids=lambda p: p.name)
def test_the_dictionary_walk_agrees_with_real_files(path: Path) -> None:
    labels = sav_labels(path)
    assert labels is not None and labels.fit()
    import pyreadstat

    _, meta = pyreadstat.read_sav(str(path), metadataonly=True, output_format="dict")
    assert len(labels.starts) == len(meta.column_names)
    assert bool(labels.targets) == bool(meta.variable_to_label)
    assert labels.encodings and all(labels.text_values_read_in(e) for e in labels.encodings)


def test_a_value_label_set_naming_no_variable_is_corrupt_before_readstat_sees_it(tmp_path: Path) -> None:
    # Found by the damaged-file fuzzer (P1-T14): ReadStat crashes the process (signal 11) on any such index.
    data = (CORPUS / "survey.sav").read_bytes()
    labels = sav_labels(CORPUS / "survey.sav")
    assert labels is not None and labels.targets
    offset, _ = labels.targets[0]
    rest = [s + 1 for s in range(labels.slots) if s not in labels.starts]  # a long string's other slots
    local = tmp_path / "input"
    for slot in [0, -1, labels.slots + 1, 2_097_157, *rest[:1]]:
        broken = bytearray(data)
        struct.pack_into("<i", broken, offset, slot)
        local.write_bytes(bytes(broken))
        with pytest.raises(ParseError) as caught:
            list(StatisticalParser().parse(ParseSource(local, SniffResult("sav", "x"))))
        assert (caught.value.reason, caught.value.detail) == (
            CORRUPT_FILE,
            "a value-label set names a variable the SPSS file does not have",
        ), slot


def test_a_dictionary_that_cannot_be_walked_gives_no_verdict(tmp_path: Path) -> None:
    data = (CORPUS / "survey.sav").read_bytes()
    local = tmp_path / "input"
    for broken in [
        data[:100],
        data[:300],
        b"$FL2" + data[4:176] + struct.pack("<i", 5) + data[180:],
        b"PK" + data,
    ]:
        local.write_bytes(broken)
        assert sav_labels(local) is None


# The Messy Data Corpus survey: slot 7 ("satisfaction", a number) has the 5 labels of the value-label record at 832.
SURVEY_2025 = Path(__file__).parents[3] / "fixtures/corpus/d_brightpath_agency/client_survey_2025.sav"
SATISFACTION, ITS_LABELS = 476, 832


def survey_with_text_labels(values: list[bytes] | None) -> bytes:
    """The survey with ``satisfaction`` turned into text of width 8, its label values replaced when given."""
    data = bytearray(SURVEY_2025.read_bytes())
    assert struct.unpack_from("<ii", data, SATISFACTION) == (2, 0)
    assert struct.unpack_from("<ii", data, ITS_LABELS) == (3, 5)
    struct.pack_into("<i", data, SATISFACTION + 4, 8)
    at = ITS_LABELS + 8
    for value in values or []:
        data[at : at + 8] = value
        at += 8 + (data[at + 8] + 8) // 8 * 8
    return bytes(data)


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        # Found by the damaged-file fuzzer (P1-T14): a number's 8 bytes (1.0 = 00 .. F0 3F) are not UTF-8.
        (None, None),
        # A legacy program wrote Windows-1252 into a file that declares UTF-8.
        ([b"M\xfcller  ", b"Stra\xdfe  ", b"caf\xe9    ", b"Z\xfcrich  ", b"S\xf8ren   "], "Müller"),
    ],
    ids=["number-bytes", "windows-1252"],
)
def test_text_label_values_readstat_cannot_convert_are_read_as_windows_1252(
    tmp_path: Path, values: list[bytes] | None, expected: str | None
) -> None:
    # ReadStat hands such a set over with no values and pyreadstat crashes the process (signal 11).
    local = tmp_path / "input"
    local.write_bytes(survey_with_text_labels(values))
    tables = by_name(snapshot(StatisticalParser().parse(ParseSource(local, SniffResult("sav", "x")))))
    assert tables["data"]["warnings"] == [
        "text is not in the encoding the file declares; it was read as Windows-1252"
    ]
    labels = [r["value"] for r in tables[LABELS_TABLE]["rows"] if r["variable"] == "satisfaction"]
    if expected is None:  # values that begin with NUL bytes: the C strings are all empty, one label is left
        assert labels == [""]
    else:
        assert len(labels) == 5 and labels[0] == expected


def test_text_label_values_no_encoding_reads_are_corrupt(tmp_path: Path) -> None:
    local = tmp_path / "input"
    local.write_bytes(
        survey_with_text_labels([b"\x81" + b" " * 7] * 5)
    )  # 0x81 is not a Windows-1252 character
    with pytest.raises(ParseError) as caught:
        list(StatisticalParser().parse(ParseSource(local, SniffResult("sav", "x"))))
    assert (caught.value.reason, caught.value.detail) == (
        CORRUPT_FILE,
        "a text variable's value labels are not text in any encoding tried",
    )


def test_variables_are_numbered_and_typed_as_readstat_does() -> None:
    f8_2, a20, a29 = 0x050802, 0x011400, 0x011D01  # display formats: F8.2, A20, A29
    labels = SavLabels()
    labels.variable(0, [f8_2, f8_2])  # slot 0
    labels.variable(20, [a20, a20])  # text of length 20 without its continuation records: slots 1 to 3
    labels.variable(0, [a29, a29])  # type 0 with a text format is text: slot 4
    labels.variable(-1, [a29, a29])  # slot 5, the rest of it
    labels.variable(0, [f8_2, f8_2])  # slot 6
    assert (labels.starts, labels.slots) == ({0: False, 1: True, 4: True, 6: False}, 7)
    labels.labels_for([5, 1], [b"A"])  # read as numbers: the last variable found is
    labels.labels_for([7, 2], [b"B"])  # read as text
    labels.labels_for([3], [b"C"])  # no variable starts there: ReadStat reads them as text
    assert labels.text_values == [b"B", b"C"]


# The survey's "client" (text of length 20, slot 2) has two continuation records; their types are at these offsets.
CLIENT_RESTS = (292, 324)


@pytest.mark.parametrize(
    ("at", "kind", "detail"),
    [
        # Found by the damaged-file fuzzer (P1-T14): the second becomes text of length 255 with no continuation
        # records of its own; ReadStat gives it 32 slots, and every value-label set names a slot between variables.
        (CLIENT_RESTS[1], 255, "a value-label set names a variable the SPSS file does not have"),
        # The first becomes a variable (text: it keeps the text display format); ReadStat gives "client" its slots
        # back and the label set of slot 5 names the new variable, whose label values (numbers) are then read as
        # Windows-1252. The rows no longer line up with the dictionary.
        (CLIENT_RESTS[0], 0, "rows from 1 of the SPSS file cannot be read (ReadstatError)"),
    ],
    ids=["second-rest-255", "first-rest-0"],
)
def test_a_damaged_continuation_record_is_corrupt_without_crashing_readstat(
    tmp_path: Path, at: int, kind: int, detail: str
) -> None:
    # Both crashed the process on Linux (signal 11) while the dictionary walk numbered slots without ReadStat's
    # rules; on Windows ReadStat reports the failed conversion instead.
    data = bytearray(SURVEY_2025.read_bytes())
    assert struct.unpack_from("<ii", data, at - 4) == (2, -1)
    struct.pack_into("<i", data, at, kind)
    local = tmp_path / "input"
    local.write_bytes(bytes(data))
    with pytest.raises(ParseError) as caught:  # reading the rows too
        snapshot(StatisticalParser().parse(ParseSource(local, SniffResult("sav", "x"))))
    assert (caught.value.reason, caught.value.detail) == (CORRUPT_FILE, detail)


# ------------------------------------------------------------------------------------------- dates out of range
@pytest.mark.parametrize(
    ("name", "fmt"),
    [
        ("dates_xpt_v8.xpt", "xpt"),
        ("sample.sas7bdat", "sas7bdat"),
        ("sample.zsav", "sav"),
        ("survey.sav", "sav"),
        ("survey.dta", "dta"),
    ],
)
def test_the_date_fallback_converts_as_pyreadstat_does(name: str, fmt: str) -> None:
    """Every date, datetime and time in the fixtures, read without conversion and converted by ``date_text``, comes
    out as pyreadstat's own conversion does (so a chunk read again never looks different)."""
    import pyreadstat

    read = getattr(pyreadstat, statistical.READERS[fmt])
    converted, meta = read(str(CORPUS / name), output_format="dict")
    raw, _ = read(str(CORPUS / name), output_format="dict", disable_datetime_conversion=True)
    checked = 0
    for column, display in meta.original_variable_types.items():
        kind = statistical.date_kind(fmt, display)
        if kind is None:
            continue
        for want, stored in zip(converted[column], raw[column], strict=True):
            if stored is not None:
                assert statistical.date_text(kind, stored, fmt) == value_text(want, numeric=True), (
                    column,
                    stored,
                )
                checked += 1
    assert checked


@pytest.mark.parametrize(
    ("fmt", "display", "kind"),
    [
        ("dta", "%td", "date"),
        ("dta", "%tdD_m_Y", "date"),
        ("dta", "%tc", "datetime"),
        ("dta", "%tcHH:MM", "time"),
        ("dta", "%tm", None),  # monthly: pyreadstat leaves it a number
        ("dta", "%10.0g", None),
        ("sav", "DATE11", "date"),
        ("sav", "ADATE10", "date"),
        ("sav", "DATETIME20", "datetime"),
        ("sav", "TIME8", "time"),
        ("sav", "F8.2", None),
        ("sas7bdat", "DATE9.", "date"),
        ("sas7bdat", "DATETIME20.", "datetime"),
        ("xpt", "TIME8.", "time"),
        ("sas7bdat", "BEST12.", None),
        ("sav", None, None),
    ],
)
def test_date_kind(fmt: str, display: str | None, kind: str | None) -> None:
    assert statistical.date_kind(fmt, display) == kind


@pytest.mark.parametrize(
    ("kind", "value", "fmt", "text"),
    [
        ("date", 23000.0, "dta", "2022-12-21"),  # days from 1960
        ("datetime", 1.7e12, "dta", "2013-11-13T22:13:20"),  # milliseconds from 1960
        ("time", 3_723_500.0, "dta", "01:02:03.500000"),
        ("date", 13_197_686_400.0, "sav", "2001-01-01"),  # seconds from 1582-10-14
        ("datetime", 12_219_379_200.0, "sav", "1970-01-01T00:00:00"),
        ("date", 0.0, "sas7bdat", "1960-01-01"),
    ],
)
def test_date_text(kind: str, value: float, fmt: str, text: str) -> None:
    assert statistical.date_text(kind, value, fmt) == text


@pytest.mark.parametrize(
    ("name", "fmt", "first"), [("survey.dta", "dta", 24166.0), ("survey.sav", "sav", 13991702400.0)]
)
def test_a_date_out_of_range_keeps_its_stored_number(
    tmp_path: Path, name: str, fmt: str, first: float
) -> None:
    """P1-T13b found it: one date past the year 9999 made the whole file CORRUPT_FILE. Now that value keeps its stored
    number, with a warning, and every other date is read as before."""
    before = parse_file(name, fmt, tmp_path)[0]["rows"]
    data = (CORPUS / name).read_bytes()
    stored = struct.pack("<d", first)
    assert data.count(stored) == 1
    local = tmp_path / "input"
    local.write_bytes(data.replace(stored, struct.pack("<d", 9.0e15)))
    table = snapshot(StatisticalParser().parse(ParseSource(local, SniffResult(fmt, "x"))))[0]
    assert [r["interviewed"] for r in table["rows"]] == ["9000000000000000"] + [
        r["interviewed"] for r in before[1:]
    ]
    assert [{**r, "interviewed": None} for r in table["rows"]] == [{**r, "interviewed": None} for r in before]
    assert table["warnings"] == [
        "1 date value is outside the years 1 to 9999; kept as the stored number (days, seconds or milliseconds from "
        "the format's origin)"
    ]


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
