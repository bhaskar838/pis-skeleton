"""Structured parser (P1-T4c, ADR-0022): JSON, NDJSON, YAML and XML flattened into related tables."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from parse_worker.contracts import (
    CORRUPT_FILE,
    STRUCTURE_TOO_COMPLEX,
    TOO_MANY_COLUMNS,
    UNKNOWN_ENCODING,
    UNSAFE_XML,
    SniffResult,
)
from parse_worker.formats import ParseError, ParseSource, default_registry, parse_to_bronze, structured
from parse_worker.formats.structured import (
    Sink,
    StructuredParser,
    Walker,
    json_locator,
    json_text,
    path_key,
    xml_shape,
)
from parse_worker.sniff import BytesSource, extension_of, sniff
from parse_worker.testing import snapshot

CORPUS = Path(__file__).parent / "corpus" / "structured"
NL = "\n"


def parse(
    tmp_path: Path,
    data: bytes,
    name: str = "input.json",
    parser: StructuredParser | None = None,
    fmt: str | None = None,
) -> list[dict[str, Any]]:
    path = tmp_path / "input"
    path.write_bytes(data)
    sniffed = sniff(BytesSource(data), extension_of(name))
    if fmt is not None:  # what the registry would route: a bare JSON string sniffs as plain text
        sniffed = SniffResult(fmt, "application/json", sniffed.extension, sniffed.encoding)
    return snapshot((parser or StructuredParser()).parse(ParseSource(path, sniffed)))


def table(tables: list[dict[str, Any]], name: str) -> dict[str, Any]:
    found = [t for t in tables if t["name"] == name]
    assert len(found) == 1, [t["name"] for t in tables]
    return found[0]


def values(t: dict[str, Any], *columns: str) -> list[tuple[Any, ...]]:
    return [tuple(row[c] for c in columns) for row in t["rows"]]


def fails(tmp_path: Path, data: bytes, name: str, parser: StructuredParser | None = None) -> ParseError:
    with pytest.raises(ParseError) as caught:
        parse(tmp_path, data, name, parser)
    return caught.value


# ------------------------------------------------------------------------------------------------------- JSON
def test_json_records_nested_objects_and_child_tables(tmp_path: Path) -> None:
    doc = {
        "orders": [
            {"id": 1, "customer": {"name": "Asha", "city": "Pune"}, "lines": [{"sku": "A"}, {"sku": "B"}]},
            {"id": 2, "lines": [{"sku": "C", "serials": ["s1", "s2"]}]},
        ]
    }
    tables = parse(tmp_path, json.dumps(doc).encode())
    assert [t["name"] for t in tables] == ["orders", "orders.lines", "orders.lines.serials"]
    orders = table(tables, "orders")
    # the top object only holds the list: no "data" table, and its children have no parent column
    assert orders["columns"] == ["id", "customer.name", "customer.city"]
    assert orders["locator"] == {"path": "$.orders[*]"}
    assert values(orders, "id", "customer.name", "__dcs_source_locator") == [
        ("1", "Asha", "path=$.orders[0]"),
        ("2", None, "path=$.orders[1]"),
    ]
    lines = table(tables, "orders.lines")
    assert lines["locator"] == {"path": "$.orders[*].lines[*]", "parent": "orders"}
    assert values(lines, "_parent_row", "sku") == [("1", "A"), ("1", "B"), ("2", "C")]
    serials = table(tables, "orders.lines.serials")
    assert values(serials, "_parent_row", "value", "__dcs_source_locator") == [
        ("3", "s1", "path=$.orders[1].lines[0].serials[0]"),
        ("3", "s2", "path=$.orders[1].lines[0].serials[1]"),
    ]


def test_parent_rows_are_the_bronze_row_numbers(tmp_path: Path) -> None:
    doc = [
        {"n": i, "kids": [{"k": f"{i}.{j}", "toys": [f"{i}.{j}.t"]} for j in range(i % 3)]} for i in range(50)
    ]
    data = json.dumps(doc).encode()
    (tmp_path / "input").write_bytes(data)
    out = tmp_path / "out"
    out.mkdir()
    datasets = parse_to_bronze(
        StructuredParser(), ParseSource(tmp_path / "input", sniff(BytesSource(data), ".json")), out
    )
    by_name = {ds.name: pq.read_table(out / ds.dataset).to_pylist() for ds in datasets}
    parents = {row["__dcs_row_number"]: row["n"] for row in by_name["data"]}
    kids = {row["__dcs_row_number"]: row for row in by_name["kids"]}
    for kid in kids.values():
        assert kid["k"].split(".")[0] == parents[int(kid["_parent_row"])]
    for toy in by_name["kids.toys"]:
        assert toy["value"] == kids[int(toy["_parent_row"])]["k"] + ".t"


def test_json_values_stay_as_written(tmp_path: Path) -> None:
    data = b'[{"a": 1.10, "b": 1e5, "c": -0.0, "d": 12345678901234567890, "e": true, "f": null, "g": "007"}]'
    (row,) = table(parse(tmp_path, data), "data")["rows"]
    assert [row[c] for c in "abcdefg"] == [
        "1.10",
        "1E+5",
        "-0.0",
        "12345678901234567890",
        "true",
        None,
        "007",
    ]
    assert json_text(False) == "false"
    with pytest.raises(TypeError):
        json_text(1.5)


def test_top_level_shapes(tmp_path: Path) -> None:
    assert values(table(parse(tmp_path, b'"hello"', fmt="json"), "document"), "value") == [("hello",)]
    scalars = table(parse(tmp_path, b"[1, 2, null]"), "data")
    assert scalars["locator"] == {"path": "$[*]"}
    assert values(scalars, "value", "__dcs_source_locator") == [
        ("1", "path=$[0]"),
        ("2", "path=$[1]"),
        (None, "path=$[2]"),
    ]
    matrix = table(parse(tmp_path, b'[["Jan", 1], ["Feb", 2, [3, 4]]]'), "data")
    assert matrix["columns"] == ["1", "2"]
    assert values(matrix, "1", "2") == [("Jan", "1"), ("Feb", "2")]
    nested = parse(tmp_path, b'[["Feb", 2, [3, 4]]]')
    assert values(table(nested, "3"), "_parent_row", "value") == [("1", "3"), ("1", "4")]
    one = table(parse(tmp_path, b'{"count": 2, "next": null}'), "document")
    assert one["locator"] == {"path": "$"}
    assert values(one, "count", "next", "__dcs_source_locator") == [("2", None, "path=$")]
    assert parse(tmp_path, b"[]") == []
    assert parse(tmp_path, b'{"items": []}') == []


def test_odd_keys_duplicates_and_empty_containers(tmp_path: Path) -> None:
    data = b'[{"first name": "A", "it\'s": 1, "a": 1, "a": 2, "meta": {}, "list": []}, {"": "blank key"}]'
    t = table(parse(tmp_path, data), "data")
    assert t["original_columns"] == ["first name", "it's", "a", ""]
    assert t["columns"] == ["first name", "it's", "a", "column_4"]
    assert t["rows"][0]["a"] == "2"
    assert t["warnings"] == [
        "1 repeated key in one record; the last value is kept",
        "2 empty lists or objects without values",
    ]
    assert path_key("first name") == "['first name']"
    assert path_key("it's") == "['it\\'s']"
    assert path_key("ok_1") == ".ok_1"
    kids = parse(tmp_path, b'{"odd key": [{"x": 1}]}')
    assert values(table(kids, "odd key"), "__dcs_source_locator") == [("path=$['odd key'][0]",)]


def test_json_in_utf16_and_with_a_utf8_bom(tmp_path: Path) -> None:
    doc = '[{"name": "Zoë ₹"}]'
    for data in ("\ufeff" + doc).encode("utf-16-le"), "\ufeff".encode() + doc.encode():
        assert values(table(parse(tmp_path, data), "data"), "name") == [("Zoë ₹",)]


def test_broken_json_says_so_without_quoting_it(tmp_path: Path) -> None:
    for data in b'{"secret": "s3cr3t", "a": [1, 2', b'{"secret": "s3cr3t"} trailing', b'[{"a": "\xff\xfe"}]':
        error = fails(tmp_path, data, "x.json")
        assert error.reason == CORRUPT_FILE
        assert "s3cr3t" not in str(error) and "trailing" not in str(error)


@pytest.mark.parametrize("data", [b'[{"a": "x\xed\xa0\x80y"}]', b'{"a": {"b": "\xed\xb0\x80"}}'])
def test_an_encoded_surrogate_is_a_corrupt_file_not_a_crash(tmp_path: Path, data: bytes) -> None:
    # Found by the damaged-file fuzzer (P1-T14): yajl passes the bytes, Python's UTF-8 decoder refuses them.
    error = fails(tmp_path, data, "x.json")
    assert (error.reason, error.detail) == (CORRUPT_FILE, "the JSON text is not valid UTF-8")


def test_limits(tmp_path: Path) -> None:
    assert fails(tmp_path, b"[" * 70 + b"]" * 70, "deep.json").reason == STRUCTURE_TOO_COMPLEX
    shallow = StructuredParser(max_depth=3)
    assert (
        fails(tmp_path, b'{"a": {"b": {"c": {"d": 1}}}}', "x.json", shallow).reason == STRUCTURE_TOO_COMPLEX
    )
    tables = json.dumps({f"k{i}": [1] for i in range(6)}).encode()
    assert fails(tmp_path, tables, "x.json", StructuredParser(max_tables=5)).reason == STRUCTURE_TOO_COMPLEX
    wide = json.dumps([{f"c{i}": i for i in range(11)}]).encode()
    assert fails(tmp_path, wide, "x.json", StructuredParser(max_columns=10)).reason == TOO_MANY_COLUMNS


def test_spill_files_are_flushed_and_removed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(structured, "SPILL_CHARS", 100)  # flush to disk many times while reading
    doc = [{"i": i, "tags": [f"t{i}"]} for i in range(300)]
    tables = parse(tmp_path, json.dumps(doc).encode())
    assert [len(t["rows"]) for t in tables] == [300, 300]
    assert values(table(tables, "tags"), "_parent_row")[-1] == ("300",)
    assert not [p for p in tmp_path.iterdir() if p.name.startswith("structured-")]


# ------------------------------------------------------------------------------- whole values = their events
def feed_events(walker: Walker, value: Any) -> None:
    """The event form of a value: what the streaming readers send. ``Walker.value`` must give the same tables."""
    if isinstance(value, dict):
        walker.start_object()
        for key, item in value.items():
            walker.key(key)
            feed_events(walker, item)
        walker.end_object()
    elif isinstance(value, list):
        walker.start_array()
        for item in value:
            feed_events(walker, item)
        walker.end_array()
    else:
        walker.scalar(json_text(value))


def walked(tmp_path: Path, values: list[Any], *, whole: bool, array_is_row: bool) -> list[dict[str, Any]]:
    work = tmp_path / ("whole" if whole else "events")
    work.mkdir(exist_ok=True)
    sink = Sink(work, max_columns=10_000)
    walker = Walker(sink, max_depth=12)
    for n, value in enumerate(values, start=1):
        walker.line = n
        walker.begin_root(array_is_row=array_is_row)
        if whole:
            walker.value(value)
        else:
            feed_events(walker, value)
    return snapshot(sink.extracted(json_locator))


_KEYS = st.sampled_from(["id", "name", "a", "b.c", "odd key", "", "x"])
_SCALARS = st.none() | st.booleans() | st.integers(-(10**20), 10**20) | st.text(max_size=5)
_JSON = st.recursive(
    _SCALARS,
    lambda inner: st.lists(inner, max_size=4) | st.dictionaries(_KEYS, inner, max_size=4),
    max_leaves=25,
)


@settings(max_examples=150, deadline=None)
@given(values=st.lists(_JSON, min_size=1, max_size=4), array_is_row=st.booleans())
def test_whole_values_give_the_same_tables_as_their_events(
    tmp_path_factory: pytest.TempPathFactory, values: list[Any], array_is_row: bool
) -> None:
    tmp = tmp_path_factory.mktemp("walk")

    def outcome(whole: bool) -> list[dict[str, Any]] | str:
        try:
            return walked(tmp, values, whole=whole, array_is_row=array_is_row)
        except ParseError as error:  # too deep: both must refuse the same values
            return error.reason

    assert outcome(whole=True) == outcome(whole=False)


def test_large_files_stream_as_events_with_the_same_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = b'[{"id": 1, "id": 2, "tags": ["a"], "o": {}}, ["t", {"k": [1]}], 3, []]'
    fast = parse(tmp_path, doc)
    monkeypatch.setattr(structured, "FAST_PATH_BYTES", 0)
    assert parse(tmp_path, doc) == fast
    assert table(fast, "data")["warnings"] == [
        "1 repeated key in one record; the last value is kept",
        "2 empty lists or objects without values",
    ]


# ----------------------------------------------------------------------------------------------------- NDJSON
def test_ndjson_lines_are_rows_and_bad_lines_are_kept(tmp_path: Path) -> None:
    data = b'{"a": 1, "items": [{"x": 1}]}\n\n{"a": 2}\nnot json\n["p", "q"]\r\n{"a": 3, "a": 4}\n'
    tables = parse(tmp_path, data, "e.ndjson")
    assert [t["name"] for t in tables] == ["data", "items", "quarantined rows"]
    data_t = table(tables, "data")
    assert values(data_t, "a", "1", "2", "__dcs_source_locator") == [
        ("1", None, None, "line=1"),
        ("2", None, None, "line=3"),
        (None, "p", "q", "line=5"),  # a line that is a list is one row
        ("4", None, None, "line=6"),
    ]
    assert data_t["warnings"] == [
        "1 blank line skipped",
        "1 line of invalid JSON moved to the quarantine table",
        "1 repeated key in one record; the last value is kept",
    ]
    assert values(table(tables, "items"), "_parent_row", "x", "__dcs_source_locator") == [
        ("1", "1", "line=1,path=$.items[0]")
    ]
    quarantine = table(tables, "quarantined rows")
    assert values(quarantine, "reason", "text", "__dcs_source_locator") == [
        ("invalid_json", "not json", "line=4")
    ]


def test_ndjson_encoding_and_depth(tmp_path: Path) -> None:
    t = table(parse(tmp_path, b'{"a": "caf\xe9"}\n{"a": "ok"}\n', "e.jsonl"), "data")
    assert t["rows"][0]["a"] == "caf\ufffd"
    assert t["warnings"] == ["1 undecodable byte replaced with U+FFFD (not valid utf-8)"]
    deep = b'{"a": 1}\n' + b"[" * 100_000 + b"]" * 100_000 + b"\n"
    assert fails(tmp_path, deep, "e.jsonl").reason == STRUCTURE_TOO_COMPLEX


def test_jsonl_extension_reads_line_by_line(tmp_path: Path) -> None:
    # Two bad lines in five: the sniffer says "json", the extension says JSON Lines.
    data = b'{"a": 1}\nbad\nworse\n{"a": 2}\n{"a": 3}\n'
    assert sniff(BytesSource(data), ".jsonl").format == "json"
    tables = parse(tmp_path, data, "x.jsonl")
    assert len(table(tables, "data")["rows"]) == 3
    assert len(table(tables, "quarantined rows")["rows"]) == 2


# ------------------------------------------------------------------------------------------------------- YAML
def test_yaml_scalars_stay_as_written(tmp_path: Path) -> None:
    data = b'---\n- {a: yes, b: 1.50, c: ~, d: null, e: "null", f: "", g: , h: !!str 007, i: 2024-01-01}\n'
    (row,) = table(parse(tmp_path, data, "x.yaml"), "data")["rows"]
    assert [row[c] for c in "abcdefghi"] == ["yes", "1.50", None, None, "null", "", None, "007", "2024-01-01"]
    assert row["__dcs_source_locator"] == "line=2,path=$[0]"


def test_yaml_anchors_aliases_and_merges(tmp_path: Path) -> None:
    data = b"""base: &b {city: Pune, zip: "411001", tags: [x]}
other: &o {zip: "000000", phone: "1"}
names: &n [Asha, Ravi]
people:
  - {name: A, <<: *b}
  - {zip: explicit, <<: *b}
  - {<<: [*o, *b], name: C}
  - {<<: plain}
copy: *n
"""
    tables = parse(tmp_path, data, "x.yaml")
    people = table(tables, "people")
    assert values(people, "name", "city", "zip", "phone", "<<") == [
        ("A", "Pune", "411001", None, None),
        (None, "Pune", "explicit", None, None),  # an explicit key wins over the merge, before or after it
        ("C", "Pune", "000000", "1", None),  # earlier mappings in a merge list win
        (None, None, None, None, "plain"),  # << with a plain value is an ordinary key
    ]
    assert people["warnings"] == []
    assert values(table(tables, "copy"), "value") == [("Asha",), ("Ravi",)]
    tags = table(tables, "people.tags")  # lists inside merged mappings arrive as well
    assert values(tags, "_parent_row", "value") == [("1", "x"), ("2", "x"), ("3", "x")]


def test_yaml_documents_are_rows(tmp_path: Path) -> None:
    data = b"a: 1\n---\na: 2\nlist: [x]\n--- [3, 4]\n"
    tables = parse(tmp_path, data, "x.yaml")
    assert values(table(tables, "document"), "a", "value", "__dcs_source_locator") == [
        ("1", None, "line=1"),
        ("2", None, "line=3"),
        (None, "3", "line=5,path=$[0]"),
        (None, "4", "line=5,path=$[1]"),
    ]
    assert values(table(tables, "list"), "_parent_row") == [("2",)]


def test_yaml_bombs_and_bad_documents(tmp_path: Path) -> None:
    lines = ['a0: &a0 ["lol", "lol", "lol", "lol", "lol", "lol", "lol", "lol", "lol"]']
    lines += [f"a{i}: &a{i} [{', '.join([f'*a{i - 1}'] * 9)}]" for i in range(1, 9)]
    assert fails(tmp_path, "\n".join(lines).encode(), "bomb.yaml").reason == STRUCTURE_TOO_COMPLEX
    chain = ["k0: &a0 {v: 1}"] + [f"k{i}: &a{i} {{x: *a{i - 1}}}" for i in range(1, 40)]
    assert fails(tmp_path, "\n".join(chain).encode(), "c.yaml").reason == STRUCTURE_TOO_COMPLEX
    assert fails(tmp_path, b"a: *nowhere\n", "x.yaml").reason == CORRUPT_FILE
    assert fails(tmp_path, b"? [a, b]\n: 1\n", "x.yaml").reason == STRUCTURE_TOO_COMPLEX
    assert fails(tmp_path, b"a: [1, 2\nb: secret\n", "x.yaml").detail == "not valid YAML near line 2"
    assert fails(tmp_path, b"a: {<<: [x]}\n", "x.yaml").reason == CORRUPT_FILE
    assert fails(tmp_path, b"a: {<<: [[x]]}\n", "x.yaml").reason == CORRUPT_FILE


def test_yaml_anchor_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(structured, "MAX_ANCHOR_EVENTS", 10)
    data = b"big: &big [" + b", ".join(b"%d" % i for i in range(20)) + b"]\n"
    assert fails(tmp_path, data, "x.yaml").reason == STRUCTURE_TOO_COMPLEX


# -------------------------------------------------------------------------------------------------------- XML
def test_xml_repeating_paths_are_decided_for_the_whole_file(tmp_path: Path) -> None:
    data = b"""<orders>
  <order id="1"><line sku="A"/></order>
  <order id="2"><line sku="B"/><line sku="C"/></order>
</orders>"""
    tables = parse(tmp_path, data, "o.xml")
    assert [t["name"] for t in tables] == ["orders/order", "orders/order/line"]
    lines = table(tables, "orders/order/line")
    assert lines["locator"] == {"path": "/orders/order/line", "parent": "orders/order"}
    assert values(lines, "_parent_row", "@sku", "__dcs_source_locator") == [
        ("1", "A", "path=/orders/order[1]/line[1]"),  # one <line> in order 1 is still a row of the line table
        ("2", "B", "path=/orders/order[2]/line[1]"),
        ("2", "C", "path=/orders/order[2]/line[2]"),
    ]
    assert table(tables, "orders/order")["columns"] == ["@id"]  # the root holds no values: no parent column


def test_xml_columns_text_and_namespaces(tmp_path: Path) -> None:
    data = b"""<?xml version="1.0"?>
<r:root xmlns:r="urn:r" xmlns:x="urn:x" version="2">
  <r:item x:code="A1">
    <r:name> padded </r:name>
    <r:price cur="INR">10.50</r:price>
    <r:empty/>
    <r:flag on="1"/>
    <r:p>Hello <r:b>bold</r:b> world</r:p>
    <r:deep><r:er><r:est>v</r:est></r:er></r:deep>
  </r:item>
  <r:item>plain text item</r:item>
</r:root>"""
    tables = parse(tmp_path, data, "x.xml")
    root = table(tables, "root")
    assert values(root, "@version", "__dcs_source_locator") == [("2", "path=/root")]
    items = table(tables, "root/item")
    assert items["columns"] == [
        "_parent_row", "@code", "name", "price/@cur", "price", "empty", "flag/@on", "p/b", "p", "deep/er/est", "text()",
    ]  # fmt: skip
    first, second = items["rows"]
    assert first["name"] == " padded "  # a leaf keeps its text exactly
    assert (first["price"], first["price/@cur"], first["empty"], first["flag/@on"]) == (
        "10.50",
        "INR",
        "",
        "1",
    )
    assert (first["p"], first["p/b"], first["deep/er/est"]) == ("Hello  world", "bold", "v")
    assert first["text()"] is None and second["text()"] == "plain text item"


def test_xml_decoding(tmp_path: Path) -> None:
    cp1252 = b'<?xml version="1.0" encoding="windows-1252"?><r><i>\x93q\x94</i><i>\x80</i></r>'
    assert values(table(parse(tmp_path, cp1252, "x.xml"), "r/i"), "text()") == [("“q”",), ("€",)]
    utf16 = '<?xml version="1.0" encoding="UTF-16"?><r><i>ä</i><i>b</i></r>'.encode("utf-16")
    assert values(table(parse(tmp_path, utf16, "x.xml"), "r/i"), "text()") == [("ä",), ("b",)]
    sjis = '<?xml version="1.0" encoding="shift_jis"?><r>あ</r>'.encode("shift_jis")
    assert fails(tmp_path, sjis, "x.xml").reason == UNKNOWN_ENCODING


def test_xml_attacks_and_broken_files(tmp_path: Path) -> None:
    laughs = b'<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "lol"><!ENTITY b "&a;&a;&a;">]><l>&b;</l>'
    assert fails(tmp_path, laughs, "x.xml").reason == UNSAFE_XML
    external = b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]><r>&x;</r>'
    assert fails(tmp_path, external, "x.xml").reason == UNSAFE_XML
    doctype_only = b'<?xml version="1.0"?><!DOCTYPE r SYSTEM "r.dtd"><r><a>1</a></r>'
    assert values(table(parse(tmp_path, doctype_only, "x.xml"), "r"), "a") == [("1",)]
    broken = fails(tmp_path, b"<r><a>secret</b></r>", "x.xml")
    assert broken.reason == CORRUPT_FILE
    assert broken.detail == "not well-formed XML at line 1, column 14"
    deep = b"<a>" * 70 + b"</a>" * 70
    assert fails(tmp_path, deep, "x.xml").reason == STRUCTURE_TOO_COMPLEX


def test_xml_path_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(structured, "MAX_XML_PATHS", 5)
    data = b"<r>" + b"".join(b"<t%d/>" % i for i in range(10)) + b"</r>"
    assert fails(tmp_path, data, "x.xml").reason == STRUCTURE_TOO_COMPLEX


def test_xml_large_flat_file_streams(tmp_path: Path) -> None:
    rows = b"".join(b'<row n="%d"><v>%d</v></row>\n' % (i, i * 2) for i in range(20_000))
    path = tmp_path / "big.xml"
    path.write_bytes(b"<rows>\n" + rows + b"</rows>\n")
    shape = xml_shape(path)
    assert shape.names == ["rows", "rows/row", "rows/row/v"]
    assert {shape.names[i] for i in shape.repeats} == {"rows/row"}
    tables = parse(tmp_path, path.read_bytes(), "big.xml")
    t = table(tables, "rows/row")
    assert len(t["rows"]) == 20_000
    assert t["rows"][-1] == {"@n": "19999", "v": "39998", "__dcs_source_locator": "path=/rows/row[20000]"}


# --------------------------------------------------------------------------------------------------- routing
@pytest.mark.parametrize(
    ("data", "ext", "score", "chosen"),
    [
        (b'{"a": 1}', ".json", 0.9, "structured"),
        (b'{"a": 1}\n{"a": 2}\n{"a": 3}\n', ".jsonl", 0.9, "structured"),
        (b"---\na: 1\n", ".yaml", 0.9, "structured"),
        (b"<r/>", ".xml", 0.8, "structured"),
        # formats with their own parser: structured stays the fallback, below the specific parser
        (b"<ENVELOPE><HEADER><TALLYREQUEST>Import</TALLYREQUEST></HEADER></ENVELOPE>", ".xml", 0.3, "tally"),
        (b'{"tallymessage": []}', ".json", 0.3, "tally"),
        (b'<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02"/>', ".xml", 0.3, "bank"),
    ],
)
def test_registry_routes_structured_files(data: bytes, ext: str, score: float, chosen: str) -> None:
    sniffed = sniff(BytesSource(data), ext)
    parser = default_registry().choose(sniffed)
    assert parser is not None and parser.name == chosen
    assert StructuredParser().detect(sniffed) == score


def test_a_tally_json_export_reads_as_plain_json_when_structured_is_asked(tmp_path: Path) -> None:
    """The fallback: even a ``.jsonl`` name does not turn a Tally export into line-delimited JSON."""
    data = b'{"tallymessage": [{"metadata": {"type": "Ledger"}, "parent": "Cash-in-Hand"}]}'
    tables = parse(tmp_path, data, "daybook.jsonl", fmt="tally-json")
    assert values(table(tables, "tallymessage"), "parent") == [("Cash-in-Hand",)]


def test_structured_does_not_claim_other_text() -> None:
    sniffed = SniffResult("text", "text/plain", ".csv")
    assert StructuredParser().detect(sniffed) == 0.0
    chosen = default_registry().choose(sniffed)
    assert chosen is not None and chosen.name == "delimited"


def test_unknown_format_is_refused(tmp_path: Path) -> None:
    (tmp_path / "input").write_bytes(b"x")
    with pytest.raises(ParseError) as caught:
        list(StructuredParser().parse(ParseSource(tmp_path / "input", SniffResult("html", "text/html"))))
    assert caught.value.reason == CORRUPT_FILE


# --------------------------------------------------------------------------------------------- golden corpus
@pytest.mark.parametrize(
    "path", sorted(p for p in CORPUS.iterdir() if p.name.count(".") == 1), ids=lambda p: p.name
)
def test_corpus_snapshots(path: Path, tmp_path: Path) -> None:
    """Sniff, route and parse each corpus file; compare with ``<file>.json``. ``DCS_UPDATE_GOLDEN=1`` rewrites
    the snapshots (review the diff: it is the parser's behaviour)."""
    data = path.read_bytes()
    sniffed = sniff(BytesSource(data), extension_of(path.name))
    parser = default_registry().choose(sniffed)
    assert parser is not None and parser.name == "structured"
    local = tmp_path / "input"
    shutil.copyfile(path, local)
    got = snapshot(parser.parse(ParseSource(local, sniffed)))
    golden = path.with_name(path.name + ".json")
    if os.environ.get("DCS_UPDATE_GOLDEN"):
        golden.write_text(json.dumps(got, ensure_ascii=False, indent=2) + NL, encoding="utf-8", newline=NL)
    assert got == json.loads(golden.read_text(encoding="utf-8"))
