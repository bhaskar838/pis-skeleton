"""A database value as DCS keeps it, and back again for a position or a cursor (ADR-0152 §7)."""

from __future__ import annotations

import ipaddress
import json
import struct
import uuid
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from dcs_connector_sdk.sql.values import LeftOut, TooLargeError, decode, encode, single


@pytest.mark.parametrize(
    ("value", "kept"),
    [
        (None, None),
        (True, True),
        (False, False),
        (42, 42),
        (-(2**70), -(2**70)),
        (Decimal("12.30"), "12.30"),
        (Decimal("-0.000001"), "-0.000001"),
        (Decimal("1E+3"), "1E+3"),
        (Decimal("NaN"), "NaN"),
        (Decimal("Infinity"), "Infinity"),
        (Decimal("-Infinity"), "-Infinity"),
        (0.1, "0.1"),
        (float("nan"), "NaN"),
        (float("inf"), "Infinity"),
        (float("-inf"), "-Infinity"),
        ("plain text", "plain text"),
        (datetime(2026, 3, 2, 9, 30, 0, 125000), "2026-03-02T09:30:00.125000"),  # noqa: DTZ001 - kept without an offset
        (
            datetime(2026, 3, 2, 9, 30, tzinfo=timezone(timedelta(hours=5, minutes=30))),
            "2026-03-02T09:30:00+05:30",
        ),
        (date(2026, 3, 2), "2026-03-02"),
        (time(23, 59, 1), "23:59:01"),
        (timedelta(days=1, hours=2, minutes=3, seconds=4, microseconds=500000), "P1DT2H3M4.5S"),
        (timedelta(0), "PT0S"),
        (timedelta(days=3), "P3D"),
        (timedelta(minutes=-90), "-PT1H30M"),
        (timedelta(seconds=7), "PT7S"),
        (uuid.UUID("12345678-1234-5678-1234-567812345678"), "12345678-1234-5678-1234-567812345678"),
        (ipaddress.ip_address("10.0.0.1"), "10.0.0.1"),
        (ipaddress.ip_address("::1"), "::1"),
        (ipaddress.ip_network("10.0.0.0/8"), "10.0.0.0/8"),
        (ipaddress.ip_interface("10.0.0.5/24"), "10.0.0.5/24"),
        (b"\x00\xffA", "\\x00ff41"),
        (bytearray(b"\x01"), "\\x01"),
        (memoryview(b"\x02"), "\\x02"),
        ({"b": [1, 2.5, None], "a": {"c": True}}, '{"b":[1,2.5,null],"a":{"c":true}}'),
        ([Decimal("12.30"), Decimal("1E+3"), 0.5], "[12.30,1E+3,0.5]"),
        ([float("nan"), Decimal("NaN")], '["NaN","NaN"]'),
        (
            {"when": datetime(2026, 1, 1, tzinfo=UTC), "raw": b"\x01"},
            '{"when":"2026-01-01T00:00:00+00:00","raw":"\\\\x01"}',
        ),
        (("a", "é"), '["a","é"]'),
    ],
)
def test_values_are_kept_as_text_numbers_booleans_or_null(value: Any, kept: Any) -> None:
    assert encode(value) == kept


def test_a_json_document_reads_back_with_its_numbers_as_written() -> None:
    text = encode({"amount": Decimal("1999.90"), "rate": 0.075, "tags": ["a"]})
    assert isinstance(text, str)
    assert json.loads(text, parse_float=Decimal) == {
        "amount": Decimal("1999.90"),
        "rate": Decimal("0.075"),
        "tags": ["a"],
    }


@pytest.mark.parametrize("value", ["x" * 11, "é" * 6, b"\x00" * 5, {"k": "x" * 10}, LeftOut()])
def test_a_value_above_the_cap_is_too_large(value: Any) -> None:
    with pytest.raises(TooLargeError):
        encode(value, max_bytes=10)


def test_a_value_at_the_cap_is_kept() -> None:
    assert encode("x" * 10, max_bytes=10) == "x" * 10
    assert encode(b"\x00" * 4, max_bytes=10) == "\\x" + "00" * 4


def test_a_type_no_engine_returns_is_refused() -> None:
    with pytest.raises(TypeError, match="object"):
        encode(object())


@pytest.mark.parametrize(
    ("value", "python_type"),
    [
        (42, int),
        (True, bool),
        (Decimal("12.30"), Decimal),
        (2.5, float),
        (datetime(2026, 3, 2, 9, 30, 0, 125000), datetime),  # noqa: DTZ001
        (datetime(2026, 3, 2, 9, 30, tzinfo=UTC), datetime),
        (date(2026, 3, 2), date),
        (time(23, 59, 1), time),
        (uuid.UUID("12345678-1234-5678-1234-567812345678"), uuid.UUID),
        (b"\x00\xff", bytes),
        ("text", str),
        (None, int),
    ],
)
def test_an_encoded_value_decodes_to_what_the_column_binds(value: Any, python_type: type[Any]) -> None:
    assert decode(encode(value), python_type) == value


def test_a_four_byte_float_is_the_shortest_number_that_is_it() -> None:
    widened = struct.unpack("<f", struct.pack("<f", 0.1))[0]
    assert widened != 0.1 and single(widened) == 0.1
    assert (single(1200.0), single(0.0), single(16777216.0)) == (1200.0, 0.0, 16777216.0)
    assert single(float("inf")) == float("inf") and str(single(float("nan"))) == "nan"


def test_decode_without_a_type_keeps_the_value() -> None:
    assert decode("x", None) == "x"
    assert decode("[1]", list) == "[1]"
    assert decode("123", int) == 123


@pytest.mark.parametrize(
    ("value", "python_type"),
    [
        ("yes", bool),
        (True, int),
        (1.5, int),
        (True, Decimal),
        ("01ff", bytes),
        ("not a date", datetime),
    ],
)
def test_a_value_that_cannot_be_decoded_says_so(value: Any, python_type: type[Any]) -> None:
    with pytest.raises(ValueError):
        decode(value, python_type)
