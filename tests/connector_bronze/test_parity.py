"""An API's records and the same records uploaded as an NDJSON file give the same Bronze (ADR-0116 §7, ADR-0022).

The Connector SDK flattens records itself (it may not import a service), so this checks it against the parse worker's
JSON engine. Records come as JSON text, parsed as each side parses it: the SDK's client with ``Decimal`` for
fractions, the file parser line by line. The tables must agree in order, columns, header cells, every value and row
number, ``_parent_row`` and warnings. Only their place differs, as ADR-0116 says:
* a file's top-level table is ``data``, its children drop that prefix;
* a stream's table is the stream, its children keep it;
* locators name the page and the record's place instead of the line;
* a list under an empty key at the top (``{"": [...]}``) is the file's ``data`` (its fallback for a table without a
  name) and the stream's ``payments.``.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from dcs_connector_sdk.bronze import BronzeWriter
from parse_worker.formats import ParseSource, parse_to_bronze
from parse_worker.formats.structured import StructuredParser
from parse_worker.sniff import BytesSource, sniff

STREAM = "payments"

# Razorpay-shaped payments (synthetic): nested objects, a notes map, lists of objects and of values, empty ones.
PAYMENTS = [
    '{"id": "pay_1", "entity": "payment", "amount": 125050, "currency": "INR", "status": "captured", '
    '"captured": true, "fee": 2951.50, "tax": 450.00, "notes": {"plan": "gold", "branch": "Pune"}, '
    '"acquirer_data": {"rrn": "123456789012", "upi_transaction_id": null}, "created_at": 1772442000}',
    '{"id": "pay_2", "entity": "payment", "amount": 99900, "currency": "INR", "status": "refunded", '
    '"captured": false, "notes": [], "refunds": [{"id": "rfnd_1", "amount": 99900, "speed": "normal"}], '
    '"offers": ["offer_A", "offer_B"], "created_at": 1772445600, "rate": 1E+5}',
    '{"id": "pay_3", "notes": {}, "items": [[1, {"sku": "A"}, ["x"]], []], "a b": "spaced", "Amount": "case", '
    '"__dcs_row_number": "claimed", "": "blank", "a,b": "comma", "x.y": "1", "x": {"y": "2"}}',
]


def _ndjson_bronze(tmp_path: Path, lines: list[str]) -> list[dict[str, Any]]:
    data = ("\n".join(lines) + "\n").encode()
    (source := tmp_path / "file" / "input").parent.mkdir(parents=True)
    source.write_bytes(data)
    (out := tmp_path / "file" / "out").mkdir()
    sniffed = sniff(BytesSource(data), ".jsonl")
    datasets = parse_to_bronze(StructuredParser(), ParseSource(source, sniffed), out)
    return [
        {
            "name": ds.name,
            "columns": ds.columns,
            "original_columns": ds.original_columns,
            "warnings": ds.warnings,
            "path": ds.locator["path"],
            "parent": ds.locator.get("parent"),
            "rows": pq.read_table(out / ds.dataset).to_pylist(),
        }
        for ds in datasets
    ]


def _api_bronze(tmp_path: Path, lines: list[str]) -> list[dict[str, Any]]:
    (work := tmp_path / "api" / "work").mkdir(parents=True)
    (out := tmp_path / "api" / "out").mkdir()
    writer = BronzeWriter(work, parser="razorpay/1.0.0")
    writer.add(STREAM, [json.loads(line, parse_float=Decimal) for line in lines], page=1)
    return [
        {
            "name": t.name,
            "columns": t.columns,
            "original_columns": t.original_columns,
            "warnings": t.warnings,
            "path": t.locator["path"],
            "parent": t.locator.get("parent"),
            "stream": t.locator["stream"],
            "rows": pq.read_table(out / t.dataset).to_pylist(),
        }
        for t in writer.finish(out)
    ]


def _file_locator_as_api(locator: str) -> str:
    """``line=3`` → ``page=1,path=$[2]``; ``line=3,path=$.lines[0]`` → ``page=1,path=$[2].lines[0]``."""
    line, _, path = locator.partition(",path=")
    index = int(line.removeprefix("line=")) - 1
    if path.startswith('"'):
        path = json.loads(path)
    whole = f"$[{index}]" + (path[1:] if path else "")
    api = f"page=1,path={whole}"
    return (
        api
        if not any(c in whole for c in ',="\\')
        else f"page=1,path={json.dumps(whole, ensure_ascii=False)}"
    )


def _api_name(file_table: dict[str, Any]) -> str:
    if file_table["path"] == "$":
        return STREAM
    if file_table["path"] == "$[''][*]":  # named "data", the file's fallback, as its own name is empty
        return f"{STREAM}."
    return f"{STREAM}.{file_table['name']}"


def assert_same_bronze(tmp_path: Path, lines: list[str]) -> None:
    file_tables, api_tables = _ndjson_bronze(tmp_path, lines), _api_bronze(tmp_path, lines)
    names = {t["name"]: _api_name(t) for t in file_tables}
    assert [names[t["name"]] for t in file_tables] == [t["name"] for t in api_tables]
    for got, want in zip(api_tables, file_tables, strict=True):
        assert got["stream"] == STREAM
        assert got["columns"] == want["columns"] and got["original_columns"] == want["original_columns"]
        assert got["warnings"] == want["warnings"]
        assert got["path"] == "$[*]" + want["path"][1:]
        assert got["parent"] == (None if want["parent"] is None else names[want["parent"]])
        assert [{k: v for k, v in r.items() if k != "__dcs_source_locator"} for r in got["rows"]] == [
            {k: v for k, v in r.items() if k != "__dcs_source_locator"} for r in want["rows"]
        ]
        assert [r["__dcs_source_locator"] for r in got["rows"]] == [
            _file_locator_as_api(r["__dcs_source_locator"]) for r in want["rows"]
        ]


def test_a_list_under_an_empty_key_is_the_one_name_apart(tmp_path: Path) -> None:
    assert_same_bronze(tmp_path, ['{"": [null]}', '{"id": "1", "": [{"x": "a"}]}'])


def test_razorpay_shaped_payments_give_the_same_bronze_both_ways(tmp_path: Path) -> None:
    assert_same_bronze(tmp_path, PAYMENTS)
    api = {t["name"]: t for t in _api_bronze(tmp_path / "again", PAYMENTS)}
    assert api["payments"]["rows"][0]["fee"] == "2951.50"  # numbers as the vendor wrote them
    assert api["payments"]["rows"][1]["rate"] == "1E+5"
    assert set(api) >= {"payments.refunds", "payments.offers", "payments.items", "payments.items.3"}


# -- any records ------------------------------------------------------------------------------------------------------
KEYS = st.sampled_from(
    ["id", "a", "b", "A", "a b", "a,b", "x", "x.y", "y", "", "__dcs_x", "lines", "Lines", "o'k"]
)
SCALARS = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-(10**20), max_value=10**20),
    st.decimals(allow_nan=False, allow_infinity=False, places=None).filter(lambda d: abs(d.adjusted()) < 30),
    st.text(max_size=6),
)
VALUES = st.recursive(
    SCALARS,
    lambda inner: st.one_of(
        st.lists(inner, max_size=3),
        st.dictionaries(KEYS, inner, max_size=4),
    ),
    max_leaves=12,
)
RECORDS = st.lists(st.dictionaries(KEYS, VALUES, max_size=5), min_size=1, max_size=5)


def _json(value: Any) -> str:
    """JSON text with each number exactly as the strategy made it."""
    if isinstance(value, dict):
        return (
            "{" + ",".join(f"{json.dumps(k, ensure_ascii=False)}:{_json(v)}" for k, v in value.items()) + "}"
        )
    if isinstance(value, list):
        return "[" + ",".join(_json(v) for v in value) + "]"
    if isinstance(value, Decimal):
        return str(value)
    return json.dumps(value, ensure_ascii=False)


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(records=RECORDS)
def test_any_records_give_the_same_bronze_both_ways(
    tmp_path_factory: Any, records: list[dict[str, Any]]
) -> None:
    assert_same_bronze(tmp_path_factory.mktemp("parity"), [_json(r) for r in records])
