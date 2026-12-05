"""A document's text as chunks (P1-T7e, ADR-0029): columns, splitting, control characters, the cap, the title."""

from __future__ import annotations

import pytest

from control_api.documents import MAX_CHUNK_CHARS, Chunker, TextColumns, TextDatasetError, split_text


def rows(*blocks: tuple[str | None, str, str | None, str]) -> list[dict[str, object]]:
    return [
        {
            "page": page,
            "kind": kind,
            "level": level,
            "text": text,
            "__dcs_row_number": n,
            "__dcs_source_locator": f"b={n}",
        }
        for n, (page, kind, level, text) in enumerate(blocks, start=1)
    ]


def column(name: str) -> dict[str, str]:
    return {"name": name, "type": "string"}


def test_the_text_columns_come_from_the_schema_snapshot() -> None:
    paged = TextColumns.of({"columns": [column("page"), column("kind"), column("level"), column("text")]})
    assert (paged.unit, paged.level) == ("page", True)
    assert paged.read() == ["page", "kind", "level", "text", "__dcs_row_number", "__dcs_source_locator"]
    deck = TextColumns.of({"columns": [column("slide"), column("kind"), column("text")]})
    assert (deck.unit, deck.level) == ("slide", False)
    flowing = TextColumns.of({"columns": [column("kind"), column("level"), column("text")]})
    assert flowing.unit is None and flowing.read()[0] == "kind"
    with pytest.raises(TextDatasetError):
        TextColumns.of({"columns": [column("region"), column("q1")]})
    with pytest.raises(TextDatasetError):
        TextColumns.of({})


def test_long_text_is_cut_at_a_space_and_never_loses_a_word() -> None:
    words = " ".join(f"word{i:04d}" for i in range(1200))  # 10,799 characters
    pieces = split_text(words)
    assert all(len(p) <= MAX_CHUNK_CHARS for p in pieces) and len(pieces) == 3
    assert " ".join(pieces) == words
    assert split_text("x" * 9000) == ["x" * 4000, "x" * 4000, "x" * 1000]  # no space: cut at the limit
    assert split_text("short") == ["short"]
    assert split_text("") == []


def test_rows_become_chunks_with_page_kind_level_and_locator() -> None:
    chunker = Chunker(TextColumns("page", True), max_chars=1_000_000)
    got = chunker.add(
        rows(
            ("1", "title", None, "Quarterly report"),
            ("1", "text", None, "   "),
            ("2", "section_header", "1", "Sales"),
            ("x", "text", "deep", "Bad\x00page\x07and\tlevel"),
        )
    )
    assert got == [
        (1, 1, 1, 1, "title", None, "Quarterly report", "b=1"),
        (2, 3, 1, 2, "section_header", 1, "Sales", "b=3"),
        (3, 4, 1, None, "text", None, "Bad page and\tlevel", "b=4"),
    ]
    assert (chunker.blocks, chunker.chunks, chunker.pages, chunker.truncated) == (3, 3, 2, False)
    assert chunker.chars == len("Quarterly report") + len("Sales") + len("Bad page and\tlevel")
    assert chunker.name == "Quarterly report"


def test_a_long_block_gives_several_chunks_of_one_block() -> None:
    chunker = Chunker(TextColumns(None, False), max_chars=1_000_000)
    long = " ".join(["lorem"] * 1500)  # 8,999 characters
    got = chunker.add(rows((None, "text", None, long), (None, "text", None, "after")))
    assert [(r[0], r[1], r[2]) for r in got] == [(1, 1, 1), (2, 1, 2), (3, 1, 3), (4, 2, 1)]
    assert (chunker.blocks, chunker.chunks, chunker.pages) == (2, 4, None)


def test_the_cap_cuts_the_document_and_says_so() -> None:
    chunker = Chunker(TextColumns("page", False), max_chars=12)
    first = chunker.add(rows(("1", "text", None, "Hello world"), ("1", "text", None, "and more text")))
    assert [r[6] for r in first] == ["Hello world", "a"]
    assert chunker.truncated and chunker.chars == 12
    assert chunker.add(rows(("2", "text", None, "never read"))) == []


def test_without_a_title_block_the_first_heading_names_the_document() -> None:
    chunker = Chunker(TextColumns(None, True), max_chars=1_000)
    chunker.add(
        rows(
            (None, "text", None, "Intro"),
            (None, "section_header", "1", "Terms"),
            (None, "section_header", "1", "Fees"),
        )
    )
    assert chunker.name == "Terms" and chunker.title is None
    assert Chunker(TextColumns(None, False), max_chars=1_000).name is None


def test_rows_without_a_row_number_are_skipped() -> None:
    chunker = Chunker(TextColumns(None, False), max_chars=1_000)
    assert (
        chunker.add([{"kind": "text", "text": "orphan"}, {"kind": None, "text": "x", "__dcs_row_number": 0}])
        == []
    )
    assert chunker.add([{"kind": None, "text": "kept", "__dcs_row_number": 7}])[0][4] == "text"
