"""Invoice and receipt fields in an image's text (P1-T7b, SPEC §5.7 "Images", ADR-0030).

SPEC asks for "invoice/receipt template detection → key-value extraction". Phase 1 has no model for it: fields are
found by rules, and they are **candidates**, values as the OCR read them (plan D8), each with the line it came from
and, where arithmetic can say something, a check. Nothing here converts or corrects a value.

1. **Lines.** The OCR's text blocks are grouped into the lines a reader sees: blocks side by side on one baseline
   form one line (``Invoice No:`` and ``INV-2024-0042`` are separate blocks to the layout model). A line is cut into
   segments where a wide gap separates its blocks (two columns). Every table row is a line too, placed where it is
   printed: a totals table whose labels the layout model kept as text joins them on their line.
2. **Document type.** The first line naming one decides: "invoice", "bill of supply", "बीजक" make an invoice;
   "receipt", "cash memo", "रसीद" a receipt. A text naming neither but with a total and another money field or a
   number is a bill. Anything else gives no fields.
3. **Fields.** Each rule is a label (``Invoice No``, ``Sub Total``, ``CGST``, …) and the kind of value that follows
   it (an identifier, a date, an amount, a name), on the same line. GSTINs, e-mail addresses and the seller's name
   (the first name on the first page that is not a label) need no label.
4. **Checks**, computed in code with decimals (never by a model): subtotal + taxes − discount + round-off = total;
   the taxes add up to the tax total; the line items' amounts add up to the subtotal (or the total); quantity × rate
   = amount on each line; a GSTIN's check character. A failed check is also a warning on the dataset.

The ``fields`` dataset has one row per candidate: ``field``, ``value``, ``evidence`` (the line) and ``check``; its
rows are located where the value was read (``page=1,line=4`` or ``page=1,table=2,row=5``).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal

from parse_docs.model import Box, Document
from parse_docs.output import column_names, printed_tables
from parse_worker.formats.base import ExtractedTable, LocatorValue, TableMeta, record_batches, row_locator

FIELDS_TABLE = "fields"
COLUMNS: list[str | None] = ["field", "value", "evidence", "check"]
CANDIDATES = "candidate values found by rules in the OCR text: check them before use"
TALL = 2.5  # a block this many times the usual line height is a paragraph and stands alone
GAP = 0.08  # a gap wider than this share of the page's width separates two segments of a line
MAX_TEXT = 200
CENT = Decimal("0.01")

_SEP = re.compile(r"^[\s:#.\-–=]*")
_DATE = re.compile(
    r"\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2}[\s\-]+[A-Za-z]{3,9}\.?[\s\-,]+\d{2,4}"
    r"|[A-Za-z]{3,9}\.?\s+\d{1,2},?\s+\d{4}"
)
# An amount as the OCR read it, misread digits included (``1,18O.00``: O for 0, l or I for 1, S for 5), so that the
# value is kept as read and its check can say it is not a number; a percentage is a rate, never an amount.
_AMOUNT = re.compile(
    r"(?<![A-Za-z])(?:(?:₹|Rs\.?|INR|\$|€|£)\s?)?\(?[-−]?[\dOoIlS][\d,.OoIlS]*\)?(?![\d.,OoIlS]*\s?%)"
)
_IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9/\-_.]*")
_GSTIN = re.compile(r"(?<![A-Z0-9])[0-9OIl]{2}[A-Z]{5}[0-9OIl]{4}[A-Z][0-9A-Z][Z2][0-9A-Z](?![A-Z0-9])")
_PAN = re.compile(r"(?<![A-Z0-9])[A-Z]{5}\d{4}[A-Z](?![A-Z0-9])")
_EMAIL = re.compile(r"[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+")
_PHONE = re.compile(r"\+?\d[\d\s\-()]{7,}\d")
_INVOICE = re.compile(r"\b(?:tax\s+invoice|invoice|bill\s+of\s+supply|proforma)\b|बीजक", re.IGNORECASE)
_RECEIPT = re.compile(r"\b(?:receipt|cash\s+memo|cash\s+bill)\b|रसीद", re.IGNORECASE)
_LETTERS = re.compile(r"[^\W\d_]")
_PAISE = re.compile(r"\d\.\d{2}\)?$")  # an amount written with two decimals: 180.00
_GSTIN_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"

MONEY = (
    "subtotal",
    "discount",
    "cgst",
    "sgst",
    "igst",
    "cess",
    "vat",
    "tax_total",
    "round_off",
    "total",
    "amount_due",
)
COMPONENT_TAXES = ("cgst", "sgst", "igst", "cess", "vat")


# ------------------------------------------------------------------------------------------- lines
@dataclass(frozen=True)
class Segment:
    left: float
    text: str


@dataclass
class Line:
    """A line as a reader sees it: its segments left to right, and where its rows say they come from."""

    page: int | None
    top: float
    segments: list[Segment]
    where: dict[str, LocatorValue]

    @property
    def text(self) -> str:
        return " ".join(s.text for s in self.segments)


def _height(box: Box) -> float:
    return box[3] - box[1]


@dataclass(frozen=True)
class _Piece:
    """What lines are made of: a text block (one segment), or a table row placed where it is printed (one segment
    per cell, never merged, located by its row in the table's dataset)."""

    box: Box
    segments: tuple[Segment, ...]
    where: dict[str, LocatorValue] | None = None


def _segments(pieces: list[_Piece], page_width: float) -> list[Segment]:
    """Left to right; neighbouring text blocks closer than the gap join into one segment (one column)."""
    segments: list[Segment] = []
    right: float | None = None
    for piece in sorted(pieces, key=lambda p: p.box[0]):
        text = piece.where is None
        if text and segments and right is not None and piece.box[0] - right <= GAP * page_width:
            last = segments[-1]
            segments[-1] = Segment(last.left, f"{last.text} {piece.segments[0].text}")
        else:
            segments += piece.segments
        right = piece.box[2] if text else None
    return segments


def _rows(pieces: list[_Piece]) -> list[list[_Piece]]:
    """Pieces grouped into visual lines: a piece joins a line when each one's middle lies within the other."""
    heights = sorted(_height(p.box) for p in pieces)
    usual = heights[len(heights) // 2] if heights else 1.0
    rows: list[list[_Piece]] = []
    for piece in sorted(pieces, key=lambda p: (p.box[1], p.box[0])):
        box = piece.box
        if _height(box) > TALL * usual:
            rows.append([piece])
            continue
        middle = (box[1] + box[3]) / 2
        for row in rows:
            top = min(p.box[1] for p in row)
            bottom = max(p.box[3] for p in row)
            if bottom - top > TALL * usual:
                continue
            if top <= middle <= bottom and box[1] <= (top + bottom) / 2 <= box[3]:
                row.append(piece)
                break
        else:
            rows.append([piece])
    return rows


def visual_lines(doc: Document) -> list[Line]:
    """Every line of text and every table row, page by page, top to bottom. A table row printed beside text (a
    totals table whose labels the layout model kept as text) is one line with it, located by the table row."""
    pieces: dict[int | None, list[_Piece]] = {}
    unplaced: list[Line] = []
    for block in doc.blocks:
        if not block.text.strip():
            continue
        if block.box is None:
            unplaced.append(Line(block.page, float("inf"), [Segment(0.0, block.text)], {}))
        else:
            pieces.setdefault(block.page, []).append(_Piece(block.box, (Segment(block.box[0], block.text),)))
    for table in printed_tables(doc):
        grid = table.grid
        for r, printed in enumerate(grid.rows, start=1):
            cells = [" ".join(c.split()) for c in printed if c.strip()]
            if not cells:
                continue
            where: dict[str, LocatorValue] = {**table.where, "row": r}
            box = grid.row_boxes[r - 1] if r <= len(grid.row_boxes) else None
            if box is None:  # the engine did not say where the row is: after the table's top, in order
                top = (grid.box[1] if grid.box else float("inf")) + r / 1000
                unplaced.append(
                    Line(grid.page, top, [Segment(float(j), c) for j, c in enumerate(cells)], where)
                )
                continue
            step = (box[2] - box[0]) / len(cells)
            segments = tuple(Segment(box[0] + j * step, c) for j, c in enumerate(cells))
            pieces.setdefault(grid.page, []).append(_Piece(box, segments, where))
    lines: list[Line] = []
    for page, placed in pieces.items():
        width = max(p.box[2] for p in placed)
        found: list[Line] = []
        for row in _rows(placed):
            located = next((p.where for p in row if p.where is not None), None)
            found.append(Line(page, min(p.box[1] for p in row), _segments(row, width), located or {}))
        found.sort(key=lambda line: line.top)
        lines += found
    lines += unplaced
    lines.sort(key=lambda line: (line.page or 0, line.top))
    numbers: dict[int | None, int] = {}
    for line in lines:
        if not line.where:
            n = numbers[line.page] = numbers.get(line.page, 0) + 1
            line.where = {**({doc.unit: line.page} if doc.unit and line.page is not None else {}), "line": n}
    return lines


# ------------------------------------------------------------------------------------------- values
def _after(rest: str) -> str:
    return _SEP.sub("", rest, count=1)


def identifier(rest: str) -> str | None:
    found = _IDENT.match(_after(rest))
    value = found.group(0).rstrip("./-") if found else ""
    return value if any(c.isdigit() for c in value) else None


def date(rest: str) -> str | None:
    found = _DATE.match(_after(rest))
    return found.group(0) if found else None


def amount(rest: str) -> str | None:
    """The last amount after the label (``CGST @ 2.5% 150.75`` → ``150.75``; percentages are rates, not amounts)."""
    found = [
        m.group(0).strip().rstrip(".,")
        for m in _AMOUNT.finditer(rest)
        if any(c.isdigit() for c in m.group(0))
    ]
    return found[-1] if found else None


def name(rest: str) -> str | None:
    text = _after(rest).strip()
    return text[:MAX_TEXT] if _LETTERS.search(text) else None


def phone(rest: str) -> str | None:
    found = _PHONE.search(rest)
    return found.group(0).strip() if found else None


def pan(rest: str) -> str | None:
    found = _PAN.search(rest)
    return found.group(0) if found else None


def money(value: str | None) -> Decimal | None:
    """An amount as written, as a number for the checks: ``₹ 1,23,456.50`` → 123456.50; ``(0.40)`` → −0.40.
    ``None`` when it does not read as a number (``1,18O.00``): the checks never guess a misread digit."""
    if value is None:
        return None
    text = re.sub(r"₹|Rs\.?|INR|\$|€|£|,|\s", "", value).replace("−", "-")
    negative = text.startswith("(") and text.endswith(")")
    text = text.strip("()")
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        return None
    number = Decimal(text)
    return -number if negative else number


def gstin_valid(value: str) -> bool:
    """The GSTIN's 15th character is its check character (a weighted sum of the first 14, base 36)."""
    if len(value) != 15 or any(c not in _GSTIN_CHARS for c in value):
        return False
    total = 0
    for i, c in enumerate(value[:14]):
        product = _GSTIN_CHARS.index(c) * (2 if i % 2 else 1)
        total += product // 36 + product % 36
    return _GSTIN_CHARS[(36 - total % 36) % 36] == value[14]


# -------------------------------------------------------------------------------------------- rules
@dataclass(frozen=True)
class Rule:
    field: str
    label: re.Pattern[str]
    value: Callable[[str], str | None]
    last: bool = False  # totals: the last one on the document is the one that counts
    same_segment: bool = False  # names: never run on into the next column


def _label(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


RULES: tuple[Rule, ...] = (
    Rule(
        "invoice_number",
        _label(r"\b(?:invoice|inv|bill|receipt|voucher|memo)\s*(?:no\b\.?|number\b|num\b|#)|बीजक\s*संख्या"),
        identifier,
    ),
    Rule("due_date", _label(r"\bdue\s+date\b|\bpayment\s+due\b"), date),
    Rule(
        "invoice_date",
        _label(r"(?<!due )\b(?:invoice\s+|bill\s+|receipt\s+)?date\b|\bdated\b|दिनांक|तारीख"),
        date,
    ),
    Rule(
        "buyer",
        _label(r"\b(?:bill(?:ed)?\s+to|buyer|customer(?:\s+name)?|sold\s+to|ship(?:ped)?\s+to|consignee)\b"),
        name,
        same_segment=True,
    ),
    Rule("pan", _label(r"\bPAN\b(?:\s*(?:no\b\.?|number\b))?"), pan),
    Rule("phone", _label(r"\b(?:ph(?:one)?|mob(?:ile)?|tel|contact)\b\.?"), phone),
    Rule(
        "subtotal",
        _label(r"\bsub\s*-?\s*total\b|\btaxable\s+(?:value|amount)\b|\bgross\s+amount\b"),
        amount,
        last=True,
    ),
    Rule("discount", _label(r"\bdiscount\b"), amount, last=True),
    Rule("cgst", _label(r"\bcgst\b"), amount, last=True),
    Rule("sgst", _label(r"\b(?:sgst|utgst)\b"), amount, last=True),
    Rule("igst", _label(r"\bigst\b"), amount, last=True),
    Rule("cess", _label(r"\bcess\b"), amount, last=True),
    Rule("vat", _label(r"\bvat\b"), amount, last=True),
    Rule("tax_total", _label(r"\btotal\s+(?:tax|gst)\b|\b(?:gst|tax)\s+amount\b"), amount, last=True),
    Rule("round_off", _label(r"\bround(?:ed|ing)?\s*-?\s*off\b"), amount, last=True),
    Rule(
        "total",
        _label(
            r"\bgrand\s+total\b|\btotal\s+amount\b|\b(?:invoice|bill|net)\s+(?:total|amount)\b|कुल"
            r"|(?<!sub)(?<!sub )(?<!sub-)\btotal\b(?!\s*(?:tax|gst|qty|quantity|items?|discount))"
        ),
        amount,
        last=True,
    ),
    Rule(
        "amount_due",
        _label(r"\b(?:amount|balance)\s+(?:due|payable)\b|\bamount\s+to\s+pay\b"),
        amount,
        last=True,
    ),
)
ANY_LABEL = re.compile("|".join(f"(?:{r.label.pattern})" for r in RULES), re.IGNORECASE)


@dataclass
class Candidate:
    field: str
    value: str
    line: Line
    check: str | None = None


def _value_after(rule: Rule, line: Line, start: int) -> str | None:
    """The text after a label, up to the next label; a name stays within the label's segment."""
    text = line.text
    if rule.same_segment:
        offset = 0
        for segment in line.segments:
            if offset <= start < offset + len(segment.text):
                return rule.value(segment.text[start - offset :])
            offset += len(segment.text) + 1
        return None
    following = ANY_LABEL.search(text, start)
    while following is not None and following.start() < start + 1:
        following = ANY_LABEL.search(text, following.end())
    return rule.value(text[start : following.start() if following else len(text)])


def _labelled(lines: list[Line]) -> dict[str, Candidate]:
    found: dict[str, Candidate] = {}
    for line in lines:
        text = line.text
        taken: list[tuple[int, int]] = []
        for rule in RULES:
            for match in rule.label.finditer(text):
                if any(a < match.end() and match.start() < b for a, b in taken):
                    continue  # "Sub Total" is the subtotal's label, not also the total's
                value = _value_after(rule, line, match.end())
                if value is None:
                    continue
                taken.append((match.start(), match.end()))
                if rule.field not in found or rule.last:
                    found[rule.field] = Candidate(rule.field, value, line)
                break
    return found


# ------------------------------------------------------------------------------------------- checks
def _above(a: Line, b: Line) -> bool:
    return (a.page or 0, a.top) < (b.page or 0, b.top)


def _sum_check(found: dict[str, Candidate], warnings: list[str]) -> None:
    total = money(found["total"].value) if "total" in found else None
    subtotal = money(found["subtotal"].value) if "subtotal" in found else None
    if total is None or subtotal is None:
        return
    taxes = [money(found[k].value) for k in COMPONENT_TAXES if k in found]
    if not taxes and "tax_total" in found:
        taxes = [money(found["tax_total"].value)]
    discount = money(found["discount"].value) if "discount" in found else Decimal(0)
    round_off = money(found["round_off"].value) if "round_off" in found else Decimal(0)
    if any(t is None for t in taxes) or discount is None or round_off is None:
        found["total"].check = "the amounts it should add up from cannot all be read as numbers"
        return
    tax = sum((t for t in taxes if t is not None), Decimal(0))
    taxes_part = " + taxes" if taxes else ""
    rounding = " + round-off" if round_off else ""
    sums = [
        (
            subtotal + tax - abs(discount) + round_off,
            f"subtotal{taxes_part}{' − discount' if discount else ''}",
        )
    ]
    if discount and _above(found["discount"].line, found["subtotal"].line):
        sums.append(
            (subtotal + tax + round_off, f"subtotal{taxes_part}")
        )  # a subtotal under its discount is net
    for expected, parts in sums:
        if abs(expected - total) <= CENT:
            found["total"].check = f"{parts}{rounding} = total"
            return
    expected, parts = sums[0]
    if parts == "subtotal" and not rounding:
        return  # nothing read between the two: the difference is taxes or charges that were not found
    found["total"].check = f"{parts}{rounding} come to {expected:.2f}, not the total as read"
    warnings.append(f"the total as read is not {parts}{rounding} ({expected:.2f})")


def _tax_check(found: dict[str, Candidate], warnings: list[str]) -> None:
    """A printed tax total against its parts (CGST + SGST, or IGST)."""
    if "tax_total" not in found:
        return
    parts = [money(found[k].value) for k in COMPONENT_TAXES if k in found]
    tax_total = money(found["tax_total"].value)
    if not parts or tax_total is None or any(p is None for p in parts):
        return
    added = sum((p for p in parts if p is not None), Decimal(0))
    if abs(added - tax_total) <= CENT:
        found["tax_total"].check = "the taxes add up to it"
    else:
        found["tax_total"].check = f"the taxes add up to {added:.2f}, not the tax total as read"
        warnings.append(f"the tax total as read is not the sum of the taxes ({added:.2f})")


def _column(names: list[str | None], pattern: str) -> int | None:
    matches = [j for j, n in enumerate(names) if n and re.search(pattern, n, re.IGNORECASE)]
    return matches[-1] if matches else None


@dataclass
class _Items:
    total: Decimal | None = None
    where: str = ""
    mismatched: list[str] = field(default_factory=list)


def _items(doc: Document) -> _Items:
    """The line-item table: the first table with an amount column whose filled body cells all read as amounts
    (rows without an amount, such as a description carried onto a second line, are skipped)."""
    for table in printed_tables(doc):
        if table.header:
            names = column_names(table.grid.rows[: table.header], table.grid.width)
            amount_col = _column(names, r"amount|total|value|amt")
            qty_col, rate_col = _column(names, r"\bqty\b|quantity"), _column(names, r"rate|price|mrp")
        else:  # a till receipt's items: no header, no labels; the last column's amounts all have their paise
            last = [row[-1].strip() for row in table.grid.rows if row[-1].strip()]
            labelled = any(ANY_LABEL.search(" ".join(row)) for row in table.grid.rows)  # a totals table
            amount_col = (
                None
                if labelled or not last or not all(_PAISE.search(v) for v in last)
                else table.grid.width - 1
            )
            qty_col = rate_col = None
        if amount_col is None:
            continue
        items, sums, counted = _Items(where=row_locator(**table.where)), Decimal(0), 0
        for r, row in enumerate(table.grid.rows[table.header :], start=table.header + 1):
            if not row[amount_col].strip() or ANY_LABEL.search(" ".join(row)):
                continue  # no amount, or a totals row printed inside the table
            value = money(row[amount_col])
            if value is None:
                break
            sums, counted = sums + value, counted + 1
            if qty_col is not None and rate_col is not None:
                qty, rate = money(row[qty_col]), money(row[rate_col])
                if qty is not None and rate is not None and abs(qty * rate - value) > CENT:
                    items.mismatched.append(row_locator(**table.where, row=r))
        else:
            if counted:
                items.total = sums
                return items
    return _Items()


def _add_check(candidate: Candidate, note: str) -> None:
    candidate.check = f"{candidate.check}; {note}" if candidate.check else note


def _items_check(found: dict[str, Candidate], items: _Items, warnings: list[str]) -> None:
    """The line amounts add up to the subtotal, or to the total (lines printed with their tax)."""
    if items.total is None:
        return
    targets = [k for k in ("subtotal", "total") if k in found and money(found[k].value) is not None]
    for key in targets:
        if abs(items.total - (money(found[key].value) or Decimal(0))) <= CENT:
            _add_check(found[key], "the line amounts add up to it")
            break
    else:
        if targets:
            note = f"the line amounts ({items.where}) add up to {items.total:.2f}"
            _add_check(found[targets[0]], note)
            warnings.append(f"{note}, not the {' or the '.join(targets)} as read")
    if items.mismatched:
        shown = ", ".join(items.mismatched[:5]) + (" …" if len(items.mismatched) > 5 else "")
        n = len(items.mismatched)
        warnings.append(
            f"{n} line{'s' if n != 1 else ''} where quantity × rate is not the amount as read: {shown}"
        )


# ------------------------------------------------------------------------------------------ fields
def _document_type(lines: list[Line], found: dict[str, Candidate]) -> Candidate | None:
    """The first line that names the document's type decides it ("Payment receipt … against invoice no. 42" is a
    receipt); a text that names none but has a total and another money field or a number is a bill."""
    for line in lines:
        named = [
            (m.start(), kind)
            for p, kind in ((_INVOICE, "invoice"), (_RECEIPT, "receipt"))
            if (m := p.search(line.text))
        ]
        if named:
            return Candidate("document_type", min(named)[1], line)
    if "total" in found and any(
        k in found for k in ("subtotal", "invoice_number", *COMPONENT_TAXES, "tax_total")
    ):
        return Candidate("document_type", "bill", found["total"].line)
    return None


def _unlabelled(doc: Document, lines: list[Line]) -> list[Candidate]:
    found: list[Candidate] = []
    first_page = min((b.page for b in doc.blocks if b.page is not None), default=None)
    seller = next(
        (
            b
            for b in doc.blocks
            if b.page == first_page
            and b.kind in ("title", "section_header", "text")
            and len(_LETTERS.findall(b.text)) >= 2
            and not any(p.search(b.text) for p in (_INVOICE, _RECEIPT, ANY_LABEL, _GSTIN, _EMAIL, _PHONE))
        ),
        None,
    )
    if seller is not None:
        line = next((ln for ln in lines if seller.text in ln.text), None)
        if line is not None:
            found.append(
                Candidate("seller", seller.text.strip()[:MAX_TEXT], line, "the first name on the page")
            )
    seen: set[str] = set()
    for line in lines:
        for match in _GSTIN.finditer(line.text):
            value = match.group(0)
            if value not in seen:
                seen.add(value)
                check = "a valid GSTIN" if gstin_valid(value) else "not a valid GSTIN as read"
                found.append(Candidate("gstin", value, line, check))
    email = next(((m.group(0), ln) for ln in lines if (m := _EMAIL.search(ln.text))), None)
    if email is not None:
        found.append(Candidate("email", email[0], email[1]))
    return found


ORDER = (
    "document_type",
    "seller",
    "invoice_number",
    "invoice_date",
    "due_date",
    "buyer",
    "gstin",
    "pan",
    "phone",
    "email",
    *MONEY,
)


def find_fields(doc: Document) -> tuple[list[Candidate], list[str]]:
    """The document's candidate fields in a fixed order, and the warnings about them; none when it is not an
    invoice, a receipt or a bill."""
    lines = visual_lines(doc)
    found = _labelled(lines)
    kind = _document_type(lines, found)
    if kind is None:
        return [], []
    warnings = [CANDIDATES]
    _sum_check(found, warnings)
    _tax_check(found, warnings)
    _items_check(found, _items(doc), warnings)
    for key, candidate in found.items():
        if key in MONEY and money(candidate.value) is None:
            candidate.check = "not a number as read"
    rows = [kind, *_unlabelled(doc, lines), *found.values()]
    rows.sort(key=lambda c: ORDER.index(c.field))
    return rows, warnings


def fields_table(candidates: list[Candidate], warnings: list[str]) -> Callable[[list[str]], ExtractedTable]:
    """The ``fields`` dataset, built when ``parse_docs.output`` asks for it (after the tables)."""

    def build(pending: list[str]) -> ExtractedTable:
        meta = TableMeta.from_headers(FIELDS_TABLE, {"content": "fields"}, COLUMNS, [*pending, *warnings])

        def rows() -> Iterator[tuple[list[str | None], str]]:
            for c in candidates:
                yield [c.field, c.value, c.line.text[:MAX_TEXT], c.check], row_locator(**c.line.where)

        return ExtractedTable(meta, record_batches(meta.columns, rows()))

    return build
