"""A read document as Bronze tables (P1-T7a, ADR-0028): names, locators, header rows, continuations, text."""

from __future__ import annotations

import pytest

from parse_docs.model import PAGE, SLIDE, Block, Document, Grid
from parse_docs.output import column_names, document_tables, header_count
from parse_worker.formats.base import ParseError
from parse_worker.testing import snapshot

SALES = [["Region", "Q1", "Q2"], ["North", "1,200", "1,350"], ["South", "980", ""]]


def tables(doc: Document) -> list[dict[str, object]]:
    return snapshot(document_tables(doc))


def test_engine_header_rows_are_used_and_capped_at_three() -> None:
    assert header_count(Grid(1, SALES, header_rows=1)) == 1
    assert header_count(Grid(1, SALES, header_rows=0)) == 0
    deep = [["a"], ["b"], ["c"], ["d"], ["e"], ["f"]]
    assert header_count(Grid(1, deep, header_rows=5)) == 3


def test_a_grid_that_is_all_header_is_read_as_data() -> None:
    assert header_count(Grid(1, [["Region", "Q1"]], header_rows=1)) == 0
    assert header_count(Grid(1, SALES, header_rows=3)) == 0


def test_without_engine_flags_the_first_row_is_a_header_when_it_reads_differently() -> None:
    assert header_count(Grid(1, SALES)) == 1
    numbers = [["1", "2"], ["3", "4"], ["5", "6"]]
    assert header_count(Grid(1, numbers)) == 0
    assert header_count(Grid(1, [["only", "row"]])) == 0


def test_header_rows_flatten_to_parent_child_names_and_spans_appear_once() -> None:
    header = [["Team", "2024", "2024"], ["Team", "H1", "H2"]]
    assert column_names(header, 3) == ["Team", "2024 / H1", "2024 / H2"]
    assert column_names([["", " Net\nAmount "]], 2) == [None, "Net Amount"]


def test_tables_are_named_and_located_by_page_and_rows_by_their_printed_number() -> None:
    doc = Document("test", PAGE, tables=[Grid(4, SALES, header_rows=1), Grid(4, SALES, header_rows=1)])
    got = tables(doc)
    assert [t["name"] for t in got] == ["page 4 table 1", "page 4 table 2"]
    assert got[1]["locator"] == {"page": 4, "table": 2}
    assert got[0]["columns"] == ["Region", "Q1", "Q2"]
    assert got[0]["rows"] == [
        {"Region": "North", "Q1": "1,200", "Q2": "1,350", "__dcs_source_locator": "page=4,table=1,row=2"},
        {"Region": "South", "Q1": "980", "Q2": None, "__dcs_source_locator": "page=4,table=1,row=3"},
    ]


def test_flowing_documents_number_tables_through_the_document_and_slides_say_slide() -> None:
    flowing = tables(Document("test", None, tables=[Grid(None, SALES, 1), Grid(None, SALES, 1)]))
    assert [(t["name"], t["locator"]) for t in flowing] == [
        ("table 1", {"table": 1}),
        ("table 2", {"table": 2}),
    ]
    assert flowing[1]["rows"][0]["__dcs_source_locator"] == "table=2,row=2"
    deck = tables(Document("test", SLIDE, tables=[Grid(3, SALES, 1)]))
    assert (deck[0]["name"], deck[0]["locator"]) == ("slide 3 table 1", {"slide": 3, "table": 1})
    assert deck[0]["rows"][0]["__dcs_source_locator"] == "slide=3,table=1,row=2"


def test_a_table_continued_under_a_repeated_header_is_one_dataset() -> None:
    first = Grid(1, [*SALES, ["East", "1", "2"]], header_rows=1)
    second = Grid(2, [["Region", "Q1", "Q2"], ["West", "5", "6"]], header_rows=1)
    got = tables(Document("test", PAGE, tables=[first, second]))
    assert len(got) == 1
    assert got[0]["locator"] == {"page": 1, "table": 1, "last_page": 2}
    assert got[0]["warnings"] == ["continued over 2 pages under a repeated header"]
    assert [r["__dcs_source_locator"] for r in got[0]["rows"]] == [
        "page=1,table=1,row=2",
        "page=1,table=1,row=3",
        "page=1,table=1,row=4",
        "page=2,table=1,row=2",  # each row keeps the page it is printed on
    ]


@pytest.mark.parametrize(
    "second",
    [
        Grid(2, [["Area", "Q1", "Q2"], ["West", "5", "6"]], header_rows=1),  # another header
        Grid(3, [["Region", "Q1", "Q2"], ["West", "5", "6"]], header_rows=1),  # not the next page
        Grid(2, [["Region", "Q1"], ["West", "5"]], header_rows=1),  # another width
        Grid(2, [["West", "5", "6"], ["East", "7", "8"]], header_rows=0),  # no header repeated
    ],
)
def test_only_a_repeated_header_on_the_next_page_continues_a_table(second: Grid) -> None:
    got = tables(Document("test", PAGE, tables=[Grid(1, SALES, header_rows=1), second]))
    assert len(got) == 2


def test_a_table_that_is_not_first_on_its_page_does_not_continue_the_previous_one() -> None:
    other = Grid(2, [["Name", "Age"], ["A", "1"]], header_rows=1)
    repeated = Grid(2, [["Region", "Q1", "Q2"], ["West", "5", "6"]], header_rows=1)
    got = tables(Document("test", PAGE, tables=[Grid(1, SALES, header_rows=1), other, repeated]))
    assert [t["name"] for t in got] == ["page 1 table 1", "page 2 table 1", "page 2 table 2"]


def test_warnings_count_merged_cells_and_say_when_no_header_was_found() -> None:
    numbers = Grid(1, [["1", "2"], ["1", "4"]], header_rows=None, spans=1)
    got = tables(Document("test", PAGE, tables=[numbers]))
    assert got[0]["columns"] == ["column_1", "column_2"]
    assert got[0]["warnings"] == [
        "no header row found; columns are numbered",
        "1 merged cell in the rows: each position a cell covers repeats its text",
    ]


def test_text_keeps_reading_order_with_page_kind_and_level() -> None:
    doc = Document(
        "test",
        PAGE,
        blocks=[
            Block(1, "section_header", 1, "Report"),
            Block(1, "text", None, "First paragraph."),
            Block(1, "text", None, "   "),
            Block(2, "list_item", None, "An item"),
            Block(None, "text", None, "Without a page"),
        ],
    )
    (text,) = tables(doc)
    assert (text["name"], text["locator"], text["columns"]) == (
        "text",
        {"content": "text"},
        ["page", "kind", "level", "text"],
    )
    assert [list(r.values()) for r in text["rows"]] == [
        ["1", "section_header", "1", "Report", "page=1,block=1"],
        ["1", "text", None, "First paragraph.", "page=1,block=2"],
        ["2", "list_item", None, "An item", "page=2,block=1"],
        [None, "text", None, "Without a page", "block=4"],
    ]


def test_flowing_text_has_no_page_column() -> None:
    (text,) = tables(
        Document("test", None, blocks=[Block(None, "title", None, "Memo"), Block(None, "text", 2, "x")])
    )
    assert text["columns"] == ["kind", "level", "text"]
    assert [r["__dcs_source_locator"] for r in text["rows"]] == ["block=1", "block=2"]


def test_document_warnings_go_on_the_first_dataset_and_text_comes_last() -> None:
    doc = Document(
        "test",
        PAGE,
        blocks=[Block(1, "text", None, "Hello")],
        tables=[Grid(1, SALES, 1)],
        warnings=["read slowly"],
    )
    got = tables(doc)
    assert [t["name"] for t in got] == ["page 1 table 1", "text"]
    assert got[0]["warnings"] == ["read slowly"] and got[1]["warnings"] == []
    only_text = tables(
        Document("test", PAGE, blocks=[Block(1, "text", None, "Hello")], warnings=["read slowly"])
    )
    assert only_text[0]["warnings"] == ["read slowly"]


def test_a_document_without_text_or_tables_is_no_tables_found() -> None:
    empty = Document("test", PAGE, blocks=[Block(1, "text", None, " ")], tables=[Grid(1, [["", ""]])])
    with pytest.raises(ParseError) as caught:
        list(document_tables(empty))
    assert caught.value.reason == "NO_TABLES_FOUND"
    scanned = Document("test", PAGE, warnings=["2 pages without a text layer (scanned) could not be read"])
    with pytest.raises(ParseError, match="scanned"):
        list(document_tables(scanned))
