"""UTF-8 mixed with a single-byte code page (P1-T14): the codec, its detection and the delimited parser's warning."""

from __future__ import annotations

import codecs
import io
import tempfile
from pathlib import Path

import pytest

from parse_worker.contracts import SniffResult
from parse_worker.formats import ParseSource
from parse_worker.formats.delimited import DelimitedParser, detect_encoding
from parse_worker.formats.mixedtext import (
    fallback_count,
    fallback_warning,
    mixed_name,
    reset_fallback,
    utf8_shape,
    without_utf8,
)
from parse_worker.testing import snapshot

NL = "\n"
MIXED = "".join(
    [
        "Name,City,Amount" + NL,
        "Asha,São Paulo,10" + NL,  # UTF-8 lines …
        "Ravi,Zürich,20" + NL,
    ]
).encode() + "".join(["Mia,Málaga,30" + NL, "Jon,München,40" + NL]).encode(
    "cp1252"
)  # … and Windows-1252 ones


# ------------------------------------------------------------------------------------------------- codec
def test_the_codec_reads_utf8_and_the_rest_with_the_code_page() -> None:
    name = mixed_name("windows-1252")
    assert name == "utf-8-or-cp1252" and codecs.lookup(name).name == name
    reset_fallback()
    assert MIXED.decode(name).splitlines()[1:] == [
        "Asha,São Paulo,10",
        "Ravi,Zürich,20",
        "Mia,Málaga,30",
        "Jon,München,40",
    ]
    assert fallback_count() == 2  # á and ü of the Windows-1252 lines
    assert (
        fallback_warning(name) == "the file mixes encodings: 2 bytes that are not UTF-8 were read as cp1252"
    )
    assert fallback_warning("utf-8") is None


def test_the_codec_decodes_incrementally_across_any_split() -> None:
    name = mixed_name("cp1252")
    whole = MIXED.decode(name)
    decoder = codecs.getincrementaldecoder(name)()
    assert (
        "".join(decoder.decode(MIXED[i : i + 1]) for i in range(len(MIXED))) + decoder.decode(b"", True)
        == whole
    )
    decoder.reset()
    decoder.decode("São".encode()[:2])  # half of ã is buffered, not guessed
    state = decoder.getstate()
    assert state[0] == b"\xc3"
    decoder.setstate(state)
    assert decoder.decode(b"\xa3o", True) == "ão"
    stream = io.TextIOWrapper(io.BytesIO(MIXED), encoding=name, newline="")
    assert stream.read() == whole


def test_bytes_the_code_page_lacks_follow_the_callers_handler() -> None:
    reset_fallback()
    assert b"ok \x81 \xe9".decode(mixed_name("cp1252"), "replace") == "ok � é"
    assert fallback_count() == 2
    with pytest.raises(UnicodeDecodeError):
        b"\x81".decode(mixed_name("cp1252"))


def test_unknown_names_are_not_claimed() -> None:
    with pytest.raises(LookupError):
        codecs.lookup("utf-8-or-no-such-code-page")


def test_shape_helpers() -> None:
    assert utf8_shape("é".encode() + b"\xe9 \xfc" + "₹".encode()) == (2, 2)
    assert without_utf8("aé".encode() + b"\xe9") == b"a?\xe9"


# --------------------------------------------------------------------------------------------- detection
def test_a_mixed_sample_gets_the_mixed_codec() -> None:
    assert detect_encoding(MIXED) == "utf-8-or-cp1252"


@pytest.mark.parametrize(
    ("text", "code_page"),
    [
        (
            "Müller,Köln,Straße\nGarçon,Málaga,Ærø\n" * 3,
            "cp1252",
        ),  # plain Windows-1252: no UTF-8 sequence at all
        ("Ä«x\n" + "Grüße aus Köln, schöne Straße\n" * 20, "cp1252"),  # one accidental UTF-8 pair among many
        ("Дірка,Київ,Їжак\nЄвген,Ірпінь,Сіль\n" * 4, "cp1251"),  # Ukrainian: some byte pairs are valid UTF-8
        (
            "名前,都市\n東京,大阪\n日本語のテキスト\n" * 4,
            "cp932",
        ),  # Shift-JIS bytes form UTF-8 sequences often
    ],
)
def test_single_code_page_text_is_not_taken_for_mixed(text: str, code_page: str) -> None:
    data = text.encode(code_page)
    found = detect_encoding(data)
    assert not found.startswith("utf-8"), found
    assert data.decode(found) == text


# --------------------------------------------------------------------------------------------------- parser
def test_the_delimited_parser_reads_a_mixed_file_and_says_so() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "input"
        path.write_bytes(MIXED)
        (table,) = snapshot(
            DelimitedParser().parse(ParseSource(path, SniffResult("text", "text/csv", ".csv")))
        )
    assert table["locator"]["encoding"] == "utf-8-or-cp1252"
    assert [r["City"] for r in table["rows"]] == ["São Paulo", "Zürich", "Málaga", "München"]
    assert table["warnings"] == ["the file mixes encodings: 2 bytes that are not UTF-8 were read as cp1252"]
