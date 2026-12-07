"""Hypothesis over CSV dialects and encodings (SPEC §13, Phase 1 tests; P1-T14).

Python's csv writer produces a table in any delimiter, quote character, quoting style and line ending, encoded in
UTF-8 (with or without a byte-order mark), UTF-16 in either byte order, a code page business exports use, or UTF-8
with Windows-1252 lines appended. Sniffed and parsed as the worker does, it must come back as one table with the
same header and rows:

* exactly, for the Unicode encodings, and for mixed files the parser reads as mixed;
* otherwise, as each row's bytes read with the encoding the parser reports. Short samples of a code page fit several
  equally well (é is the same byte in four of them), and a "mixed" file whose UTF-8 rows are plain ASCII is just a
  code page file, so the text may come back in a sibling code page; the table's shape, the numbers and every ASCII
  character must not depend on that guess.

``services/parse_worker/tests/test_delimited.py`` has the fast version (UTF-8 and UTF-16, ``"`` only).
"""

from __future__ import annotations

import csv
import io
import os
import tempfile
from pathlib import Path
from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from parse_worker.formats import ParseSource
from parse_worker.formats.delimited import DELIMITERS, DelimitedParser
from parse_worker.sniff import BytesSource, sniff
from parse_worker.testing import snapshot

NL = "\n"
BOM = chr(0xFEFF)
FUZZ = settings(
    max_examples=int(os.environ.get("DCS_FUZZ_EXAMPLES", "60")),
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.too_slow],
)
_NAMES = st.from_regex(r"[A-Za-z]([A-Za-z ]{0,8}[A-Za-z])?", fullmatch=True).filter(
    lambda s: s.lower() not in {"y", "n", "yes", "no", "true", "false"}
)
# Words each encoding's exports hold: detection reads text, and letter soup is not text (three random bytes read
# as well in Shift-JIS as in Windows-1252). ポ is 83 7C in Shift-JIS: a "|" byte inside a character.
CODE_PAGES = {
    "cp1252": [
        "Müller",
        "Köln",
        "Straße",
        "Zürich",
        "Garçon",
        "Málaga",
        "Søren",
        "José",
        "café",
        "€ 12",
        "£ 5",
    ],
    "cp1250": ["Łódź", "Kraków", "Wrocław", "Gdańsk", "Poznań", "żółć", "Bielsko-Biała", "Žilina", "Česká"],
    "cp1251": ["Москва", "Київ", "Ірпінь", "Новосибирск", "Жуков", "Щука", "Євген", "Їжак", "рубль"],
    "iso8859_15": ["Müller", "Köln", "Œuvre", "€ 12", "Straße", "Garçon", "Málaga"],
    "cp932": ["東京", "大阪", "山田太郎", "名前", "金額", "ポイント", "カタカナ", "日本語", "株式会社"],
    "gb18030": ["北京", "上海", "张伟", "名字", "金额", "中文", "深圳市", "有限公司"],
}
UNICODE = ["utf-8", "utf-8-sig", "utf-16-le", "utf-16-be"]
UNICODE_WORDS = ["São Paulo", "₹ 1,200", "中文", "Zoë", "Ελλάδα", "😀"]
MIXED = "mixed"  # UTF-8 rows, then Windows-1252 rows
MIXED_WORDS = ["São Paulo", "Zürich", "Málaga", "München", "Garçon", "Søren"]

Case = tuple[bytes, str, list[str], list[list[str]], list[str]]


@st.composite
def written(draw: st.DrawFn) -> Case:
    """``(file, encoding, header, rows, each row's encoding)``: column 1 holds integers so the header is
    detectable, the others words of the encoding mixed with quotes, line breaks and the delimiter."""
    encoding = draw(st.sampled_from([*UNICODE, *CODE_PAGES, MIXED]))
    delimiter = draw(st.sampled_from(DELIMITERS))
    quote = draw(st.sampled_from(['"', "'"]))
    words = MIXED_WORDS if encoding == MIXED else CODE_PAGES.get(encoding, UNICODE_WORDS)
    # The other quote character stays out: unquoted, it would open a field for a reader that tries it. Other
    # candidate delimiters stay out too: with them a file is ambiguous for any reader.
    pieces = st.sampled_from([*words, "ab", "XY", "09", " ", quote, NL, chr(13), delimiter])
    width = draw(st.integers(1, 5))
    header = draw(st.lists(_NAMES, min_size=width, max_size=width, unique_by=str.casefold))
    text = st.lists(pieces, max_size=4).map("".join)
    row = st.tuples(st.integers(0, 10**6).map(str), st.lists(text, min_size=width - 1, max_size=width - 1))
    rows = draw(st.lists(row.map(lambda r: [r[0], *r[1]]), min_size=1, max_size=12))
    # With ' and minimal quoting, a file whose quotes change no field count (a value 'n/a') reads either way:
    # only quoting every field, as SQL-style exports do, says which quote is meant.
    quoting = csv.QUOTE_ALL if quote == "'" else draw(st.sampled_from([csv.QUOTE_MINIMAL, csv.QUOTE_ALL]))
    terminator = draw(st.sampled_from(["\r\n", NL]))

    def csv_text(records: list[list[str]]) -> str:
        buffer = io.StringIO()
        out = csv.writer(
            buffer, delimiter=delimiter, quotechar=quote, quoting=quoting, lineterminator=terminator
        )
        out.writerows(records)
        return buffer.getvalue()

    # A mixed file: the first half written by a UTF-8 program, the rest appended by a Windows-1252 one.
    if encoding == MIXED:
        half = (len(rows) + 1) // 2
        data = csv_text([header, *rows[:half]]).encode() + csv_text(rows[half:]).encode("cp1252")
        return data, encoding, header, rows, ["utf-8"] * half + ["cp1252"] * (len(rows) - half)
    if encoding.startswith("utf-16"):
        data = (BOM + csv_text([header, *rows])).encode(encoding)
    else:
        data = csv_text([header, *rows]).encode(encoding)
    return data, encoding, header, rows, [encoding] * len(rows)


def parse(data: bytes) -> list[dict[str, Any]]:
    with tempfile.TemporaryDirectory(prefix="dcs-csv-") as tmp:
        path = Path(tmp) / "input"
        path.write_bytes(data)
        sniffed = sniff(BytesSource(data), ".csv")
        assert sniffed.format == "text", sniffed
        return snapshot(DelimitedParser().parse(ParseSource(path, sniffed)))


def body(table: dict[str, Any]) -> list[list[str | None]]:
    return [[r[c] for c in table["columns"]] for r in table["rows"]]


@FUZZ
@given(written())
def test_any_dialect_and_encoding_reads_back(case: Case) -> None:
    data, encoding, header, rows, row_encodings = case
    tables = parse(data)
    assert [t["name"] for t in tables] == ["data"], [t.get("warnings") for t in tables]
    (table,) = tables
    assert table["original_columns"] == header
    reported = table["locator"]["encoding"]
    if encoding in UNICODE:
        expected = rows
    else:  # each row's bytes read with the reported codec: exact for the mixed codec, consistent otherwise
        expected = [
            [cell.encode(written_as).decode(reported, "replace") for cell in row]
            for row, written_as in zip(rows, row_encodings, strict=True)
        ]
        assert [r[0] for r in body(table)] == [r[0] for r in rows]
        if reported.startswith("utf-8-or-"):
            assert expected == rows
    assert body(table) == expected, (encoding, reported, table["warnings"])
