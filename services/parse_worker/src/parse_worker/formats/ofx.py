"""OFX statements (P1-T6c, ADR-0027): ``.ofx``, Quicken ``.qfx`` and QuickBooks Web Connect ``.qbo`` files.

OFX 1.x is SGML: a ``KEY:VALUE`` header, then tags where a value's end tag is usually left out
(``<TRNAMT>-12.50`` followed by the next tag). OFX 2.x is XML. One tolerant reader takes both: a tag followed by
text is a value; a tag followed by another tag opens an aggregate, closed by its end tag. An aggregate left open
when its parent closes was an empty element, and what was read inside it belongs to the parent.

* **Tables:** ``statements`` (one row per bank, credit-card or investment statement: the account, the period, the
  balances, and the reply's status around it), ``transactions`` (``STMTTRN``; ``_parent_row`` is the statement),
  ``balances`` (``BALLIST``), ``investment transactions``, ``positions``, ``open orders`` (investment statements;
  ``_type`` is the record's tag: ``BUYSTOCK``, ``INCOME``, ``POSMF``, …), ``securities`` (``SECLIST``) and
  ``sign-on`` (the institution: ``FI/ORG``, ``FI/FID``, ``INTU.BID``, ``DTSERVER``).
* **Columns** are OFX's tags, with the aggregates between the row and the value: ``TRNTYPE``, ``DTPOSTED``,
  ``TRNAMT``, ``FITID``, ``NAME``, ``MEMO``, ``PAYEE/CITY``; on a statement ``CURDEF``, ``BANKACCTFROM/ACCTID``,
  ``BANKTRANLIST/DTSTART``, ``LEDGERBAL/BALAMT``, ``STATUS/CODE`` (the statement response's own tag,
  ``STMTRS``, is left out of the paths). A tag repeated in one row keeps every value, one per line.
* **Values** as received (plan D8): ``20240401120000.000[-5:EST]``, ``-12.50``. Entities (``&amp;``, ``&#233;``) are
  decoded and the spaces and line breaks around a value are formatting, not data.
* **Encoding:** a byte-order mark, else UTF-8 when the bytes (the first 64 KiB) are UTF-8 and not plain ASCII, else
  the header's character set (OFX 1.x ``CHARSET:1252``; ``ISO-8859-1`` is read as Windows-1252, as browsers do) or
  the XML declaration, else detected.

Rows locate as ``line=17``, the row's start tag. Values outside every table (other message sets) are counted.
"""

from __future__ import annotations

import codecs
import io
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from parse_worker.contracts import CORRUPT_FILE, STRUCTURE_TOO_COMPLEX, UNKNOWN_ENCODING
from parse_worker.formats.base import ParseError
from parse_worker.formats.delimited import detect_encoding
from parse_worker.formats.structured import MAX_DEPTH, Sink, _Row, _Table
from parse_worker.formats.textio import MAX_LINE, SAMPLE_BYTES

CHUNK = 1024 * 1024  # characters read at a time
MAX_TOKEN = MAX_LINE  # characters in one value or tag
MAX_RECORD_VALUES = 1_000_000  # values in one row (one row is held in memory until its end tag)
HEAD_BYTES = 4096

TOKEN = re.compile(r"<(?:(/?)\s*([A-Za-z0-9][A-Za-z0-9._:-]*)[^<>]*|[?!][^<>]*)>")
ENTITY = re.compile(r"&(#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z]{2,6});")
NAMED = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'", "nbsp": "\xa0"}
DECLARED = re.compile(r"""^\s*<\?xml[^>]*?encoding\s*=\s*["']([A-Za-z0-9._-]{1,40})["']""")
LATIN = frozenset({"1252", "WINDOWS-1252", "ISO-8859-1", "8859-1", "LATIN-1", "LATIN1"})

STATEMENT_WRAPPERS = frozenset({"STMTTRNRS", "CCSTMTTRNRS", "INVSTMTTRNRS"})
RESPONSES = frozenset({"STMTRS", "CCSTMTRS", "INVSTMTRS"})
SIGN_ON = "SONRS"
LISTS = {
    "BANKTRANLIST": "transactions",
    "BALLIST": "balances",
    "INVTRANLIST": "investment transactions",
    "INVPOSLIST": "positions",
    "INVOOLIST": "open orders",
    "SECLIST": "securities",
}
MIXED = frozenset({"INVTRANLIST", "INVPOSLIST", "INVOOLIST", "SECLIST"})  # lists of several record kinds
STATEMENTS = "statements"
TABLES = [  # (name, locator path, child of statements): the order they are handed out in
    (STATEMENTS, "STMTTRNRS", False),
    ("transactions", "BANKTRANLIST/STMTTRN", True),
    ("balances", "BALLIST/BAL", True),
    ("investment transactions", "INVTRANLIST", True),
    ("positions", "INVPOSLIST", True),
    ("open orders", "INVOOLIST", True),
    ("securities", "SECLIST", False),
    ("sign-on", SIGN_ON, False),
]
OPEN, CLOSE, TEXT = 1, 2, 0


# ---------------------------------------------------------------------------------------------- encoding
def ofx_encoding(path: Path, hint: str | None) -> str:
    """The codec to read the file with: see the module docstring."""
    if hint:
        return hint
    with path.open("rb") as fh:
        head = fh.read(SAMPLE_BYTES)
    complete = len(head) < SAMPLE_BYTES
    if not head.isascii():  # an ASCII start says nothing: the header decides, else detection
        try:
            codecs.getincrementaldecoder("utf-8")().decode(head, final=complete)
        except UnicodeDecodeError:
            pass
        else:
            return "utf-8"
    text = head[:HEAD_BYTES].decode("latin-1")
    declared: str | None = None
    if text.lstrip().upper().startswith("OFXHEADER"):
        header = {}
        for line in text.split("<", 1)[0].splitlines():
            key, sep, value = line.partition(":")
            if sep:
                header[key.strip().upper()] = value.strip().upper()
        charset = header.get("CHARSET", "")
        if header.get("ENCODING") in ("UTF-8", "UNICODE"):
            declared = "utf-8"
        elif charset in LATIN:
            declared = "cp1252"
        elif charset.isdigit():
            declared = f"cp{charset}"
        elif charset and charset != "NONE":
            declared = charset
    else:
        match = DECLARED.match(text)
        declared = match.group(1) if match else None
    if declared:
        try:
            return codecs.lookup(declared).name
        except LookupError:
            raise ParseError(UNKNOWN_ENCODING, "the declared OFX character set is not supported") from None
    return detect_encoding(head, complete=complete)


# ---------------------------------------------------------------------------------------------- tokens
def _entity(match: re.Match[str]) -> str:
    name = match.group(1)
    if not name.startswith("#"):
        return NAMED.get(name.lower(), match.group(0))
    code = int(name[2:], 16) if name[1] in "xX" else int(name[1:])
    if code == 0 or 0xD800 <= code <= 0xDFFF or code > 0x10FFFF:
        return match.group(0)
    return chr(code)


def unescape(text: str) -> str:
    return ENTITY.sub(_entity, text) if "&" in text else text


def tokens(text: io.TextIOBase) -> Iterator[tuple[int, str, int]]:
    """``(OPEN | CLOSE, TAG, line)`` and ``(TEXT, text, line)`` in file order; tag names in upper case."""
    buffer = ""
    line = 1
    done = False
    while not done:
        data = text.read(CHUNK)
        if data:
            buffer += data
            cut = buffer.rfind("<")  # everything before the last ``<`` is complete
            if cut <= 0:
                if len(buffer) > MAX_TOKEN:
                    raise ParseError(
                        CORRUPT_FILE,
                        f"a value or tag of the OFX file is longer than {MAX_TOKEN:,} characters",
                    )
                continue
        else:
            done = True
            cut = len(buffer)
        part, buffer = buffer[:cut], buffer[cut:]
        pos = 0
        for match in TOKEN.finditer(part):
            if match.start() > pos:
                segment = part[pos : match.start()]
                if len(segment) > MAX_TOKEN:
                    raise ParseError(
                        CORRUPT_FILE, f"a value of the OFX file is longer than {MAX_TOKEN:,} characters"
                    )
                yield TEXT, segment, line
                line += segment.count("\n")
            name = match.group(2)
            if name is not None and not match.group(0).endswith("/>"):  # ``<MEMO/>``: an empty element
                yield (CLOSE if match.group(1) else OPEN), name.upper(), line
            line += match.group(0).count("\n")
            pos = match.end()
        if pos < len(part):
            segment = part[pos:]
            if len(segment) > MAX_TOKEN:
                raise ParseError(
                    CORRUPT_FILE, f"a value of the OFX file is longer than {MAX_TOKEN:,} characters"
                )
            yield TEXT, segment, line
            line += segment.count("\n")


# ---------------------------------------------------------------------------------------------- records
@dataclass(eq=False)
class _Node:
    tag: str
    parent: _Node | None
    phantom: bool = False  # never closed: an empty element, not an aggregate
    record: _Record | None = None  # the row this element starts


@dataclass(eq=False)
class _Record:
    table: _Table
    row: _Row
    kind: str | None  # ``_type``
    leaves: list[tuple[_Node | None, str, str]] = field(default_factory=list)  # (parent element, tag, value)


class _Reader:
    def __init__(self, sink: Sink, max_depth: int) -> None:
        self.sink = sink
        self.max_depth = max_depth
        self.stack: list[_Node] = []
        self.pending: tuple[str, int] | None = None  # a start tag whose content is not known yet
        self.last_leaf: str | None = None  # the value just read, whose end tag may follow
        self.records = 0
        self.outside = 0
        self.stray = 0
        statements = sink.table((STATEMENTS,), STATEMENTS, "STMTTRNRS", None)
        for name, path, child in TABLES[1:]:
            sink.table((name,), name, path, statements if child else None)

    # ------------------------------------------------------------------------------------------ tokens
    def open(self, tag: str, line: int) -> None:
        self.flush_pending()
        self.last_leaf = None
        self.pending = (tag, line)

    def flush_pending(self) -> None:
        """The pending start tag was followed by another start tag: it opens an aggregate."""
        if self.pending is not None:
            tag, line = self.pending
            self.pending = None
            self.push(tag, line)

    def text(self, value: str) -> None:
        if self.pending is not None and value.strip():
            tag, _ = self.pending
            self.pending = None
            self.leaf(tag, unescape(value).strip())
            self.last_leaf = tag
        # otherwise formatting, or the OFX 1.x header before ``<OFX>``

    def close(self, tag: str) -> None:
        if self.pending is not None:
            pending, _ = self.pending
            self.pending = None
            if pending == tag:
                return  # ``<MEMO></MEMO>``: an empty element
        if self.last_leaf == tag:
            self.last_leaf = None
            return  # the end tag of the value just read
        self.last_leaf = None
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i].tag == tag:
                break
        else:
            self.stray += 1
            return
        while len(self.stack) > i + 1:
            node = self.stack.pop()
            node.phantom = True
            self.end(node)
        self.end(self.stack.pop())

    def finish(self) -> list[str]:
        self.pending = None  # a start tag with nothing after it: an empty element
        unclosed = len(self.stack)
        while self.stack:
            self.end(self.stack.pop())
        warnings = []
        if unclosed:
            warnings.append("the file ends before its elements are closed; it may be cut off")
        if self.outside:
            warnings.append(f"{self.outside:,} values outside the statements, lists and sign-on are not read")
        if self.stray:
            warnings.append(f"{self.stray:,} end tags match no open element and were ignored")
        return warnings

    # ------------------------------------------------------------------------------------------- rows
    def current(self) -> _Record | None:
        for node in reversed(self.stack):
            if node.record is not None:
                return node.record
        return None

    def push(self, tag: str, line: int) -> None:
        if len(self.stack) >= self.max_depth:
            raise ParseError(STRUCTURE_TOO_COMPLEX, f"elements nested deeper than {self.max_depth} levels")
        parent = self.stack[-1] if self.stack else None
        node = _Node(tag, parent)
        enclosing = self.current()
        table: str | None = None
        kind: str | None = None
        if tag in STATEMENT_WRAPPERS or (tag in RESPONSES and enclosing is None):
            table = STATEMENTS
        elif tag == SIGN_ON:
            table = "sign-on"
        elif parent is not None and parent.tag in LISTS:
            table = LISTS[parent.tag]
            kind = tag if parent.tag in MIXED else None
        if table is not None:
            target = self.sink.tables[(table,)]
            linked = target.parent is not None and enclosing is not None and enclosing.table is target.parent
            row = self.sink.open_row(target, enclosing.row if linked and enclosing else None, line, "")
            node.record = _Record(target, row, kind)
        self.stack.append(node)

    def leaf(self, tag: str, value: str) -> None:
        record = self.current()
        if record is None:
            self.outside += 1
            return
        if len(record.leaves) >= MAX_RECORD_VALUES:
            raise ParseError(STRUCTURE_TOO_COMPLEX, f"a record with more than {MAX_RECORD_VALUES:,} values")
        record.leaves.append((self.stack[-1] if self.stack else None, tag, value))

    def end(self, node: _Node) -> None:
        record = node.record
        if record is None:
            return
        statement = record.table.name == STATEMENTS
        values: dict[str, str] = {}
        if record.kind:
            values["_type"] = record.kind
        for parent, tag, value in record.leaves:
            names = [tag]
            step = parent
            while step is not None and step is not node:
                if not step.phantom and not (statement and step.tag in RESPONSES):
                    names.append(step.tag)
                step = step.parent
            column = "/".join(reversed(names))
            old = values.get(column)
            values[column] = value if old is None else f"{old}\n{value}"
        for column, value in values.items():
            self.sink.set(record.row, column, value)
        self.sink.close_row(record.row)
        record.leaves = []
        self.records += 1


def read_ofx(text: io.TextIOBase, sink: Sink, *, max_depth: int = MAX_DEPTH) -> int:
    """Every statement, list record and sign-on of the file into the sink; returns how many rows there were."""
    reader = _Reader(sink, max_depth)
    for kind, value, line in tokens(text):
        if kind == OPEN:
            reader.open(value, line)
        elif kind == CLOSE:
            reader.close(value)
        else:
            reader.text(value)
    sink.warnings.extend(reader.finish())
    return reader.records


__all__ = ["ofx_encoding", "read_ofx", "tokens", "unescape"]
