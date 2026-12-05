"""Invoice and receipt fields (P1-T7b, ADR-0030): lines from positioned blocks and table rows, document types, label
rules, values kept as read, and the arithmetic checks."""

from __future__ import annotations

from decimal import Decimal

from parse_docs.fields import (
    CANDIDATES,
    amount,
    find_fields,
    gstin_valid,
    money,
    visual_lines,
)
from parse_docs.model import Block, Box, Document, Grid

VALID_GSTIN = "27AAPFU0939F1ZV"


def b(text: str, left: float, top: float, width: float = 120, kind: str = "text", page: int = 1) -> Block:
    return Block(page, kind, None, text, (left, top, left + width, top + 10))


def fields(doc: Document) -> dict[str, tuple[str, str | None, str]]:
    """field → (value, check, row locator), the last one of each field."""
    from parse_worker.formats.base import row_locator

    rows, _ = find_fields(doc)
    return {c.field: (c.value, c.check, row_locator(**c.line.where)) for c in rows}


def invoice(*extra: Block, tables: list[Grid] | None = None) -> Document:
    blocks = [
        b("Sharma Traders", 40, 30, 200, "section_header"),
        b("TAX INVOICE", 400, 30),
        b(f"GSTIN: {VALID_GSTIN}", 40, 50, 180),
        b("Invoice No:", 380, 70, 60),
        b("INV-2026-0042", 450, 70, 90),
        b("Bill To: Mehta Stores", 40, 85, 140),
        b("Date: 05/12/2026", 380, 85, 110),
        *extra,
    ]
    return Document("test", "page", blocks=blocks, tables=tables or [])


def items(
    rows: list[list[str]], box: Box = (40, 150, 540, 250), row_boxes: list[Box | None] | None = None
) -> Grid:
    return Grid(1, rows, header_rows=1, box=box, row_boxes=row_boxes or [])


# ------------------------------------------------------------------------------------------------- lines
def test_blocks_on_one_baseline_make_a_line_and_columns_stay_apart() -> None:
    lines = visual_lines(invoice())
    texts = [(line.text, [s.text for s in line.segments]) for line in lines]
    assert texts[2] == ("Invoice No: INV-2026-0042", ["Invoice No: INV-2026-0042"])  # two blocks, one segment
    assert texts[3] == (
        "Bill To: Mehta Stores Date: 05/12/2026",
        ["Bill To: Mehta Stores", "Date: 05/12/2026"],
    )
    assert [line.where for line in lines][:2] == [{"page": 1, "line": 1}, {"page": 1, "line": 2}]


def test_a_tall_block_stands_alone_and_unplaced_blocks_come_last() -> None:
    doc = Document(
        "test",
        "page",
        blocks=[
            b("Notes", 40, 30),
            Block(1, "text", None, "a paragraph over several lines", (200, 40, 500, 140)),
            Block(1, "text", None, "no position", None),
            b("Total 10.00", 40, 300),
        ],
    )
    assert [line.text for line in visual_lines(doc)] == [
        "Notes",
        "a paragraph over several lines",
        "Total 10.00",
        "no position",
    ]


def test_a_totals_table_beside_its_labels_is_one_line_located_by_the_table_row() -> None:
    totals = Grid(
        1,
        [["Sub Total", "440.00"], ["Discount", "40.00"], ["", "400.00"]],
        header_rows=0,
        box=(500, 300, 600, 360),
        row_boxes=[(500, 300, 600, 310), (500, 320, 600, 330), (540, 340, 600, 350)],
    )
    doc = Document(
        "test", "page", blocks=[b("Patil Hardware", 40, 30, 200), b("Total", 380, 340, 40)], tables=[totals]
    )
    lines = visual_lines(doc)
    assert [(line.text, line.where) for line in lines][-1] == (
        "Total 400.00",
        {"page": 1, "table": 1, "row": 3},
    )
    found = fields(doc)
    assert found["total"] == ("400.00", "subtotal − discount = total", "page=1,table=1,row=3")
    assert found["document_type"][0] == "bill"


# ---------------------------------------------------------------------------------------------- fields
def test_an_invoice_gives_its_fields_in_order_with_their_lines() -> None:
    doc = invoice(
        b("PAN No: AAPFU0939F", 40, 100, 160),
        b("Sub Total", 380, 300, 60),
        b("1,000.00", 480, 300, 50),
        b("CGST @ 9%", 380, 315, 60),
        b("90.00", 480, 315, 50),
        b("SGST @ 9 %", 380, 330, 60),
        b("90.00", 480, 330, 50),
        b("Grand Total", 380, 345, 60),
        b("₹ 1,180.00", 480, 345, 50),
        b("Contact: accounts@sharma.example  Ph: +91 98200 12345", 40, 400, 400),
    )
    rows, warnings = find_fields(doc)
    assert [c.field for c in rows] == [
        "document_type",
        "seller",
        "invoice_number",
        "invoice_date",
        "buyer",
        "gstin",
        "pan",
        "phone",
        "email",
        "subtotal",
        "cgst",
        "sgst",
        "total",
    ]
    found = fields(doc)
    assert found["document_type"] == ("invoice", None, "page=1,line=1")
    assert found["seller"] == ("Sharma Traders", "the first name on the page", "page=1,line=1")
    assert found["invoice_number"][0] == "INV-2026-0042"
    assert found["invoice_date"][0] == "05/12/2026"
    assert found["buyer"][0] == "Mehta Stores"  # the name stays in its column; the date is the next one's
    assert found["gstin"] == (VALID_GSTIN, "a valid GSTIN", "page=1,line=2")
    assert found["pan"][0] == "AAPFU0939F"
    assert found["phone"][0] == "+91 98200 12345"
    assert found["email"][0] == "accounts@sharma.example"
    assert found["cgst"][0] == "90.00"  # the rate (9 %) is not the amount
    assert found["total"] == ("₹ 1,180.00", "subtotal + taxes = total", "page=1,line=9")  # kept as read
    assert warnings == [CANDIDATES]


def test_due_dates_are_not_invoice_dates_and_sub_totals_are_not_totals() -> None:
    doc = invoice(
        b("Due Date: 04/01/2027", 380, 100, 140),
        b("Sub-total 500.00", 380, 300, 140),
        b("Total Qty 6", 40, 300, 100),
        b("Total Tax 25.00", 380, 315, 140),
        b("Total 525.00", 380, 330, 140),
    )
    found = fields(doc)
    assert (found["invoice_date"][0], found["due_date"][0]) == ("05/12/2026", "04/01/2027")
    assert (found["subtotal"][0], found["tax_total"][0], found["total"][0]) == ("500.00", "25.00", "525.00")
    assert found["total"][1] == "subtotal + taxes = total"


def test_a_receipt_in_hindi() -> None:
    doc = Document(
        "test",
        "page",
        blocks=[
            b("अन्नपूर्णा मिठाई", 40, 20, 200, "section_header"),
            b("रसीद", 40, 40),
            b("दिनांक: 05/12/2026", 40, 60, 160),
            b("कुल 250.00", 40, 200, 160),
        ],
    )
    found = fields(doc)
    assert found["document_type"][0] == "receipt"
    assert found["seller"][0] == "अन्नपूर्णा मिठाई"
    assert (found["invoice_date"][0], found["total"][0]) == ("05/12/2026", "250.00")


def test_the_first_line_naming_a_type_decides_it() -> None:
    doc = Document(
        "test",
        "page",
        blocks=[
            b("PAYMENT RECEIPT", 40, 20, 200),
            b("Against Invoice No: 42", 40, 40, 200),
            b("Total 10.00", 40, 60),
        ],
    )
    assert fields(doc)["document_type"][0] == "receipt"


def test_text_that_is_no_invoice_receipt_or_bill_gives_no_fields() -> None:
    doc = Document(
        "test", "page", blocks=[b("SHOP TIMINGS", 40, 20, 200), b("Mon to Sat 10 am to 8 pm", 40, 40, 200)]
    )
    assert find_fields(doc) == ([], [])
    total_only = Document("test", "page", blocks=[b("Total 10.00", 40, 20)])
    assert find_fields(total_only) == ([], [])  # a total alone does not make a bill


# ---------------------------------------------------------------------------------------------- checks
def test_a_total_that_does_not_add_up_is_flagged_and_warned() -> None:
    doc = invoice(
        b("Sub Total 440.00", 380, 300, 140),
        b("Discount 40.00", 380, 315, 140),
        b("Total 440.00", 380, 330, 140),
    )
    rows, warnings = find_fields(doc)
    total = next(c for c in rows if c.field == "total")
    assert total.check == "subtotal − discount come to 400.00, not the total as read"
    assert warnings == [CANDIDATES, "the total as read is not subtotal − discount (400.00)"]


def test_a_subtotal_printed_under_its_discount_is_net_of_it() -> None:
    doc = invoice(
        b("Discount 40.00", 380, 300, 140),
        b("Sub Total 400.00", 380, 315, 140),
        b("Total 400.00", 380, 330, 140),
    )
    assert fields(doc)["total"][1] == "subtotal = total"


def test_round_off_and_tax_totals_are_checked() -> None:
    doc = invoice(
        b("Taxable Value 999.60", 380, 300, 160),
        b("IGST 179.93", 380, 315, 160),
        b("Total GST 179.93", 380, 330, 160),
        b("Round Off (0.53)", 380, 345, 160),
        b("Invoice Total 1,179.00", 380, 360, 160),
    )
    found = fields(doc)
    assert found["total"][1] == "subtotal + taxes + round-off = total"
    assert found["round_off"][0] == "(0.53)"
    assert found["tax_total"][1] == "the taxes add up to it"


def test_misread_amounts_are_kept_as_read_and_never_guessed() -> None:
    doc = invoice(b("Sub Total 1,000.00", 380, 300, 140), b("Grand Total 1,18O.00", 380, 330, 160))
    found = fields(doc)
    assert found["total"] == ("1,18O.00", "not a number as read", "page=1,line=6")
    misread = invoice(b("GSTIN 27AAPFUO939F1ZV", 40, 120, 200))  # O read for 0
    assert ("27AAPFUO939F1ZV", "not a valid GSTIN as read") in [
        (c.value, c.check) for c in find_fields(misread)[0] if c.field == "gstin"
    ]


def test_line_items_add_up_and_each_line_is_quantity_times_rate() -> None:
    table = items(
        [
            ["Item", "Qty", "Rate", "Amount"],
            ["Rice", "2", "450.00", "900.00"],
            ["(basmati, 5 kg)", "", "", ""],  # a description carried onto a second line
            ["Oil", "4", "150.00", "500.00"],  # 4 × 150 is 600
            ["Total", "", "", "1,400.00"],  # a totals row inside the table
        ]
    )
    doc = invoice(b("Sub Total 1,400.00", 380, 300, 140), b("Total 1,400.00", 380, 330, 140), tables=[table])
    rows, warnings = find_fields(doc)
    subtotal = next(c for c in rows if c.field == "subtotal")
    assert subtotal.check == "the line amounts add up to it"
    assert warnings[-1] == "1 line where quantity × rate is not the amount as read: page=1,table=1,row=4"


def test_lines_printed_with_their_tax_add_up_to_the_total_and_a_wrong_sum_is_warned() -> None:
    table = items([["Item", "Taxable Value", "GST", "Total"], ["Rice", "1,000.00", "50.00", "1,050.00"]])
    doc = invoice(
        b("Sub Total 1,000.00", 380, 300, 140), b("Grand Total 1,050.00", 380, 330, 160), tables=[table]
    )
    assert fields(doc)["total"][1] == "the line amounts add up to it"
    wrong = invoice(
        b("Sub Total 900.00", 380, 300, 140), b("Grand Total 950.00", 380, 330, 160), tables=[table]
    )
    _, warnings = find_fields(wrong)
    assert (
        warnings[-1]
        == "the line amounts (page=1,table=1) add up to 1050.00, not the subtotal or the total as read"
    )


def test_a_receipts_items_without_a_header_are_its_lines() -> None:
    table = Grid(
        1,
        [["Kaju katli", "180.00"], ["Samosa x 4", "60.00"], ["Chai x 2", "40.00"]],
        header_rows=0,
        box=(40, 100, 300, 160),
    )
    doc = Document(
        "test", "page", blocks=[b("CASH RECEIPT", 40, 20), b("TOTAL 280.00", 40, 200)], tables=[table]
    )
    assert fields(doc)["total"] == ("280.00", "the line amounts add up to it", "page=1,line=2")


# ---------------------------------------------------------------------------------------------- values
def test_amounts_as_numbers_for_the_checks_only() -> None:
    assert money("₹ 1,23,456.50") == Decimal("123456.50")
    assert money("Rs. 99") == Decimal(99)
    assert money("(0.40)") == Decimal("-0.40")
    assert money("−0.40") == Decimal("-0.40")
    assert money("1,18O.00") is None and money("12.3.4") is None and money(None) is None
    assert amount(": CGST @ 2.5% 150.75") == "150.75"
    assert amount(" 1,180.00.") == "1,180.00"
    assert amount(" @ 18 %") is None


def test_gstin_check_characters() -> None:
    assert gstin_valid(VALID_GSTIN)
    assert not gstin_valid("27AAPFU0939F1ZW")
    assert not gstin_valid("27AAPFU0939F1Z")
