"""Tally exports (P1-T6b, SPEC §5.7 "Accounting exports"): TallyPrime and Tally.ERP 9 XML, and TallyPrime's native
JSON (JSONEX) → one table per kind of master or voucher, with child tables for their lists (ADR-0026).

**What is read.** A Tally XML export is an envelope (``ENVELOPE/HEADER/BODY/IMPORTDATA``) around ``TALLYMESSAGE``
elements (``COLLECTION`` in an HTTP export); each element inside one is an object: a ``VOUCHER``, ``LEDGER``,
``GROUP``, ``STOCKITEM``, ``UNIT``, …. The JSON export has the same objects in its ``tallymessage`` array, each with
a ``metadata`` object that names its type. The company (``SVCURRENTCOMPANY``, ``svCurrentCompany``) is added to
every table's locator.

**Tables.** One per object type (``vouchers``, ``ledgers``, ``groups``, ``stock items``, …; another type is named
after its tag). A list inside an object is a child table named after it (``vouchers / ledger entries``,
``vouchers / inventory entries / batch allocations``) whose rows start with ``_parent_row``. Tally writes a voucher's
ledger lines as ``ALLLEDGERENTRIES`` or ``LEDGERENTRIES`` (and its stock lines as ``ALLINVENTORYENTRIES`` or
``INVENTORYENTRIES``) depending on the voucher's view: both land in one table, with ``_list`` saying which. A list
item that holds only lists has no row; its lists hang from the row above it (``companies / zone / tax``).

**Columns** are Tally's field names in lowercase, the same for XML and JSON, so one mapping template reads both:
``date``, ``vouchernumber``, ``partyledgername``, ``amount``. An object's attributes (XML) or ``metadata`` keys
(JSON) are ``@vchtype``, ``@remoteid``, …; an attribute of a field is ``gstregistration.taxtype``. A value list
(``ADDRESS.LIST``, a ledger's names and aliases in ``NAME.LIST``, a user-defined field) is one column with one value
per line; its type declaration (``TYPE="String"``) is not data and is left out. Tally writes every field of an
object, most of them empty: empty fields are left out, so a column exists only where some row has a value.

**Values** as received (plan D8): ``20240401``, ``-11800.00``, `` 200 Kg``, ``50.00/Kg``; yes/no as Tally wrote them
(``Yes``/``No`` in XML, ``true``/``false`` in JSON). Tally marks "not applicable" with the control character U+0004
(``&#4; Primary``); XML 1.0 forbids it, so the reader lets it, and stray control characters, through instead of
rejecting the file, and the value keeps it.

Rows locate as ``object=12`` (the twelfth object in the file) and, in child tables,
``object=12,path=ledgerentries[2]/billallocations[1]`` (1-based, in the file's order). One object is held in memory
at a time; limits: nesting depth, elements per object, tables and columns. XML goes through defusedxml
(``UNSAFE_XML`` for entity declarations and external references).
"""

from __future__ import annotations

import codecs
import io
import re
import tempfile
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import IO, Any
from xml.etree.ElementTree import Element
from xml.etree.ElementTree import ParseError as XMLParseError

import ijson  # type: ignore[import-untyped]
from defusedxml import DefusedXmlException
from defusedxml.ElementTree import iterparse

from parse_worker.contracts import (
    CORRUPT_FILE,
    NO_TABLES_FOUND,
    STRUCTURE_TOO_COMPLEX,
    UNKNOWN_ENCODING,
    UNSAFE_XML,
    SniffResult,
)
from parse_worker.formats.base import ExtractedTable, ParseError, ParseSource, row_locator
from parse_worker.formats.delimited import detect_encoding
from parse_worker.formats.structured import (
    MAX_COLUMNS,
    MAX_DEPTH,
    MAX_LOCATOR,
    MAX_TABLES,
    Sink,
    _Row,
    _Table,
    _Utf8,
    json_text,
)

MAX_OBJECT_NODES = (
    1_000_000  # elements (XML) or JSON values in one object: one object is held in memory at a time
)
SAMPLE_BYTES = 64 * 1024  # start of an XML file that decides its encoding when it has no byte-order mark
LIST = ".list"
LIST_COLUMN = "_list"
CONTAINERS = frozenset({"TALLYMESSAGE", "COLLECTION"})  # elements whose children are objects

OBJECT_TABLES = {
    "voucher": "vouchers",
    "ledger": "ledgers",
    "group": "groups",
    "stockitem": "stock items",
    "stockgroup": "stock groups",
    "stockcategory": "stock categories",
    "unit": "units",
    "godown": "godowns",
    "costcentre": "cost centres",
    "costcategory": "cost categories",
    "currency": "currencies",
    "vouchertype": "voucher types",
    "company": "companies",
    "budget": "budgets",
    "payhead": "pay heads",
    "attendancetype": "attendance types",
    "taxunit": "tax units",
    "object": "objects",  # a JSON object whose metadata names no type
}
# Two names for one list, by voucher view: one table, ``_list`` keeps the name the file used.
CANONICAL = {"allledgerentries": "ledgerentries", "allinventoryentries": "inventoryentries"}
SYNONYMS = frozenset(CANONICAL) | frozenset(CANONICAL.values())
LIST_TABLES = {
    "ledgerentries": "ledger entries",
    "inventoryentries": "inventory entries",
    "inventoryentriesin": "inventory entries in",
    "inventoryentriesout": "inventory entries out",
    "billallocations": "bill allocations",
    "bankallocations": "bank allocations",
    "batchallocations": "batch allocations",
    "accountingallocations": "accounting allocations",
    "categoryallocations": "category allocations",
    "costcentreallocations": "cost centre allocations",
    "inventoryallocations": "inventory allocations",
    "ratedetails": "rate details",
    "languagename": "names",
}


# ---------------------------------------------------------------------------------------------------- records
@dataclass
class Record:
    """One object or list item, the same for XML and JSON: its values by column and its list items in order."""

    values: dict[str, str] = field(default_factory=dict)
    lists: list[tuple[str, int, Record]] = field(default_factory=list)  # (list name, 1-based index, item)

    def add(self, column: str, value: str | None) -> None:
        """A value for ``column``; empty values are not data, a repeated column keeps every value, one per line."""
        if value is None or not value.strip():
            return
        old = self.values.get(column)
        self.values[column] = value if old is None else f"{old}\n{value}"

    @property
    def empty(self) -> bool:
        return not self.values and not self.lists


def field_name(tag: str) -> str:
    """A tag or attribute as a column name: lowercase; a user-defined field keeps its ``udf:`` prefix."""
    if tag.startswith("{"):
        namespace, _, local = tag[1:].partition("}")
        return f"udf:{local.lower()}" if namespace.lower() == "tallyudf" else local.lower()
    return tag.lower()


def _value_list(element: Element, name: str) -> list[str | None] | None:
    """The values of a ``NAME.LIST`` that holds only ``NAME`` leaves (``ADDRESS.LIST``), or None for a record."""
    if element.text and element.text.strip():
        return None
    items = list(element)
    if all(len(item) == 0 and field_name(item.tag) == name for item in items):
        return [item.text for item in items]
    return None


def xml_record(element: Element, restore: Callable[[str | None], str | None]) -> Record:
    record = Record()
    for name, value in element.attrib.items():
        record.add("@" + field_name(name), restore(value))
    seen: Counter[str] = Counter()
    for child in element:
        tag = field_name(child.tag)
        if tag.endswith(LIST):
            name = tag[: -len(LIST)]
            values = _value_list(child, name)
            if values is not None:
                for text in values:
                    record.add(name, restore(text))
                continue
            seen[name] += 1
            item = xml_record(child, restore)
            if not item.empty:
                record.lists.append((name, seen[name], item))
        elif len(child) == 0:
            record.add(tag, restore(child.text))
            for name, value in child.attrib.items():
                record.add(f"{tag}.{field_name(name)}", restore(value))
        else:  # a field with fields of its own: flattened under its name
            record.add(tag, restore(child.text))
            _merge(record, tag, xml_record(child, restore))
    return record


def _merge(record: Record, prefix: str, inner: Record) -> None:
    for column, value in inner.values.items():
        record.add(prefix if column == "value" else f"{prefix}.{column.removeprefix('@')}", value)
    for name, index, item in inner.lists:
        record.lists.append((f"{prefix}.{name}", index, item))


_HEADER_KEYS = frozenset({"metadata", "type", "is_list", "desc", "index"})


def _plain(item: Any) -> bool:
    if isinstance(item, dict):
        return (
            "value" in item and set(item) <= {"value", "desc"} and not isinstance(item["value"], dict | list)
        )
    return not isinstance(item, list)


def _json_value_list(items: list[Any]) -> list[str | None] | None:
    """The values of a JSON value list (``[{"type": "String"}, "line 1", "line 2"]``), or None for records."""
    if items and isinstance(items[0], dict) and items[0]:
        head = items[0]
        if (head.get("metadata") is True or {k.lower() for k in head} <= _HEADER_KEYS) and all(
            _plain(i) for i in items[1:]
        ):
            items = items[1:]
    if all(_plain(i) for i in items):
        return [json_text(i["value"] if isinstance(i, dict) else i) for i in items]
    return None


def json_record(obj: dict[str, Any], *, top: bool = False) -> Record:
    record = Record()
    seen: Counter[str] = Counter()
    for raw_key, value in obj.items():
        key = raw_key.lower()
        if key == "metadata" and isinstance(value, dict):
            for name, meta in value.items():
                if not (top and name.lower() == "type") and not isinstance(meta, dict | list):
                    record.add("@" + name.lower(), json_text(meta))
        elif isinstance(value, list):
            values = _json_value_list(value)
            if values is not None:
                for text in values:
                    record.add(key, text)
                continue
            for item in value:
                seen[key] += 1
                if isinstance(item, dict):
                    inner = json_record(item)
                else:  # a value among records: an item with one column
                    inner = Record()
                    inner.add("value", json_text(item) if not isinstance(item, list) else None)
                if not inner.empty:
                    record.lists.append((key, seen[key], inner))
        elif isinstance(value, dict):
            _merge(record, key, json_record(value))
        else:
            record.add(key, json_text(value))
    return record


def json_kind(obj: dict[str, Any]) -> str:
    for key, value in obj.items():
        if key.lower() == "metadata" and isinstance(value, dict):
            for name, kind in value.items():
                if name.lower() == "type" and isinstance(kind, str) and kind.strip():
                    return kind.strip().lower()
    return "object"


# ---------------------------------------------------------------------------------------------------- output
class Emitter:
    """Writes objects and their list items to the sink: an object's row, then its items' rows, depth first."""

    def __init__(self, sink: Sink) -> None:
        self.sink = sink
        self.objects = 0  # objects seen, empty ones included: the ``object=`` locator counts them all
        self.emitted = 0

    def object(self, kind: str, record: Record) -> None:
        self.objects += 1
        if record.empty:
            return
        table = self.sink.table((kind,), OBJECT_TABLES.get(kind, kind), kind, None)
        self._emit(table, record, None, "", None)
        self.emitted += 1

    def _emit(
        self, table: _Table, record: Record, parent: _Row | None, path: str, list_name: str | None
    ) -> None:
        row = self.sink.open_row(table, parent, self.objects, path)
        if list_name in SYNONYMS:
            self.sink.set(row, LIST_COLUMN, list_name)
        for column, value in record.values.items():
            self.sink.set(row, column, value)
        self.sink.close_row(row)
        self._lists(table, row, record, path, ())

    def _lists(self, owner: _Table, row: _Row, record: Record, path: str, via: tuple[str, ...]) -> None:
        """The list items of ``record`` as rows of child tables of ``owner``. An item that holds only lists has no
        row (a table without columns is not handed out, and its children would lose their parent): its lists hang
        from ``row``, and the locator path still names it."""
        for name, index, item in record.lists:
            canonical = CANONICAL.get(name, name)
            step = f"{name}[{index}]"
            here = f"{path}/{step}" if path else step
            if not item.values:
                self._lists(owner, row, item, here, (*via, canonical))
                continue
            chain = (*via, canonical)
            base = owner.key if isinstance(owner.key, tuple) else (owner.key,)  # always a tuple here
            child = self.sink.table(
                (*base, *(("via", v) for v in via), canonical),
                " / ".join([owner.name, *(LIST_TABLES.get(c, c) for c in chain)]),
                "/".join([owner.path, *chain]),
                owner,
            )
            self._emit(child, item, row, here, name)


def locate(index: int, path: str) -> str:
    return row_locator(object=index, path=path) if path else row_locator(object=index)


# -------------------------------------------------------------------------------------------------------- XML
# XML 1.0 forbids U+0004 (``&#4;``), which Tally writes on purpose, and other control characters. They travel
# through the XML parser as two private-use characters (``ESC`` + U+F700 + code) and are restored in each value;
# a literal ``ESC`` in the file is doubled on the way in, so restoring is exact.
ESC = ""
_RAW = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")
_REFERENCE = re.compile(r"&#(?:[xX]([0-9a-fA-F]{1,8})|([0-9]{1,10}));")
_RESTORE = re.compile(f"{ESC}(.)", re.S)
_DECLARED = re.compile(rb"""^\s*<\?xml[^>]*?encoding\s*=\s*["']([A-Za-z0-9._-]{1,40})["']""")


def _shield(char: str) -> str:
    code = ord(char)
    if char == ESC:
        return ESC + ESC
    if 0 < code < 0x20:
        return ESC + chr(0xF700 + code)
    return "�"  # NUL (no text column can hold it), U+FFFE, U+FFFF: not characters a value can keep


def _shield_reference(match: re.Match[str]) -> str:
    code = int(match.group(1), 16) if match.group(1) else int(match.group(2))
    if code == 0xF8F0:
        return ESC + ESC
    if (
        code in (0x9, 0xA, 0xD)
        or 0x20 <= code <= 0xD7FF
        or 0xE000 <= code <= 0xFFFD
        or 0x10000 <= code <= 0x10FFFF
    ):
        return match.group(0)
    return _shield(chr(code)) if code < 0x20 else "�"


def shield(text: str) -> str:
    return _REFERENCE.sub(_shield_reference, _RAW.sub(lambda m: _shield(m.group(0)), text))


def restore(text: str | None) -> str | None:
    if text is None or ESC not in text:
        return text
    return _RESTORE.sub(lambda m: ESC if m.group(1) == ESC else chr(ord(m.group(1)) - 0xF700), text)


class _Shielded(io.TextIOBase):
    """The decoded file as the XML parser reads it, shielded; a reference cut by a read boundary waits for the next."""

    def __init__(self, text: IO[str]) -> None:
        super().__init__()
        self._text = text
        self._tail = ""
        self._first = True

    def readable(self) -> bool:
        return True

    def read(self, size: int | None = -1) -> str:
        while True:
            chunk = self._text.read(size if size and size > 0 else -1)
            if self._first:
                chunk, self._first = chunk.removeprefix("﻿"), False
            data, self._tail = self._tail + chunk, ""
            if chunk:
                cut = data.rfind("&", max(0, len(data) - 16))
                if cut != -1 and ";" not in data[cut:]:
                    data, self._tail = data[:cut], data[cut:]
                if not data:
                    continue
            return shield(data)


_ERRORS = "dcs-tally-replace"
_undecodable = threading.local()


def _replace_and_count(exc: UnicodeError) -> tuple[str, int]:
    if not isinstance(exc, UnicodeDecodeError):
        raise exc
    _undecodable.count = getattr(_undecodable, "count", 0) + (exc.end - exc.start)
    return "�", exc.end


codecs.register_error(_ERRORS, _replace_and_count)


def xml_encoding(path: Path, hint: str | None) -> str:
    """The byte-order mark's encoding, else the declared one, else UTF-8 or the most likely code page."""
    if hint:
        return hint
    with path.open("rb") as fh:
        head = fh.read(SAMPLE_BYTES)
    declared = _DECLARED.match(head)
    if declared:
        name = declared.group(1).decode("ascii")
        try:
            codec = codecs.lookup(name).name
        except LookupError:
            raise ParseError(UNKNOWN_ENCODING, "the declared XML encoding is not supported") from None
        if not codec.startswith(("utf-16", "utf-32")):  # without a byte-order mark the bytes say otherwise
            return codec
    return detect_encoding(head, complete=len(head) < SAMPLE_BYTES)


def read_xml(source: ParseSource, emitter: Emitter, *, max_depth: int, max_nodes: int) -> str | None:
    """Every object of the file, in order; returns the company the export names, if any."""
    company: str | None = None
    encoding = xml_encoding(source.path, source.sniff.encoding)
    stack: list[Element] = []
    container: int | None = None  # stack depth of the TALLYMESSAGE (or COLLECTION) being read
    nodes = 0
    with source.path.open("rb") as raw:
        text = io.TextIOWrapper(raw, encoding=encoding, errors=_ERRORS, newline="")
        try:
            for event, element in iterparse(_Shielded(text), events=("start", "end")):
                if event == "start":
                    stack.append(element)
                    if len(stack) > max_depth:
                        raise ParseError(STRUCTURE_TOO_COMPLEX, f"elements nested more than {max_depth} deep")
                    if container is not None:
                        nodes += 1
                        if nodes > max_nodes:
                            raise ParseError(
                                STRUCTURE_TOO_COMPLEX, f"a Tally object has more than {max_nodes:,} elements"
                            )
                    elif field_name(element.tag).upper() in CONTAINERS:
                        container = len(stack)
                    continue
                depth = len(stack)
                stack.pop()
                if container is not None and depth == container + 1:
                    emitter.object(field_name(element.tag), xml_record(element, restore))
                    nodes = 0
                elif container is not None and depth == container:
                    container = None
                elif container is None and company is None and field_name(element.tag) == "svcurrentcompany":
                    company = restore(element.text)
                if stack and (container is None or depth <= container + 1):
                    stack[-1].remove(element)  # read: let it go (one object in memory at a time)
        except DefusedXmlException:
            raise ParseError(UNSAFE_XML, "the file declares entities or external references") from None
        except XMLParseError as exc:
            line, column = getattr(exc, "position", (0, 0))
            raise ParseError(CORRUPT_FILE, f"not well-formed XML at line {line}, column {column}") from None
    return company.strip() if company and company.strip() else None


# ------------------------------------------------------------------------------------------------------- JSON
def _is_messages(prefix: str) -> bool:
    low = prefix.lower()
    return low in ("tallymessage", "tallymessage.item") or low.endswith(
        (".tallymessage", ".tallymessage.item")
    )


def read_json(source: ParseSource, emitter: Emitter, *, max_depth: int, max_nodes: int) -> str | None:
    """Every object in a ``tallymessage`` array (or a lone ``tallymessage`` object), wherever it sits."""
    company: str | None = None
    encoding = source.sniff.encoding
    variable: dict[str, str] = {}
    with source.path.open("rb") as raw:
        stream: IO[bytes]
        if encoding in (None, "utf-8"):
            stream = raw
        elif encoding == "utf-8-sig":
            raw.read(3)
            stream = raw
        else:
            stream = _Utf8(io.TextIOWrapper(raw, encoding=encoding, errors=_ERRORS))  # type: ignore[assignment]
        builder: Any = None
        item_prefix = ""
        nodes = depth = 0
        try:
            for prefix, event, value in ijson.parse(stream, use_float=False):
                if builder is not None:
                    builder.event(event, value)
                    nodes += 1
                    if nodes > max_nodes:
                        raise ParseError(
                            STRUCTURE_TOO_COMPLEX, f"a Tally object has more than {max_nodes:,} values"
                        )
                    if event in ("start_map", "start_array"):
                        depth += 1
                        if depth > max_depth:
                            raise ParseError(
                                STRUCTURE_TOO_COMPLEX, f"values nested more than {max_depth} deep"
                            )
                    elif event in ("end_map", "end_array"):
                        depth -= 1
                        if depth == 0 and prefix == item_prefix:
                            obj = builder.value
                            emitter.object(json_kind(obj), json_record(obj, top=True))
                            builder = None
                    continue
                if event == "start_map" and _is_messages(prefix):
                    builder = ijson.ObjectBuilder()
                    builder.event(event, value)
                    item_prefix, nodes, depth = prefix, 1, 1
                elif prefix.lower().endswith("static_variables.item"):
                    if event == "start_map":
                        variable = {}
                    elif (
                        event == "end_map"
                        and company is None
                        and variable.get("name", "").lower() == "svcurrentcompany"
                    ):
                        company = variable.get("value")
                elif event == "string" and prefix.lower().endswith(
                    ("static_variables.item.name", "static_variables.item.value")
                ):
                    variable[prefix.rsplit(".", 1)[1].lower()] = value
        except ijson.JSONError:
            raise ParseError(CORRUPT_FILE, "not valid JSON (or cut off)") from None  # ijson quotes the file
    return company.strip() if company and company.strip() else None


# ----------------------------------------------------------------------------------------------------- parser
@dataclass
class TallyParser:
    name: str = "tally"
    version: str = "1"
    formats: frozenset[str] = frozenset({"tally-xml", "tally-json"})
    max_depth: int = MAX_DEPTH
    max_tables: int = MAX_TABLES
    max_columns: int = MAX_COLUMNS
    max_object_nodes: int = MAX_OBJECT_NODES

    def detect(self, sniff: SniffResult) -> float:
        return 0.9 if sniff.format in self.formats else 0.0

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        with tempfile.TemporaryDirectory(dir=source.path.parent, prefix="tally-") as work:
            sink = Sink(Path(work), max_tables=self.max_tables, max_columns=self.max_columns)
            emitter = Emitter(sink)
            _undecodable.count = 0
            read = read_json if source.sniff.format == "tally-json" else read_xml
            company = read(source, emitter, max_depth=self.max_depth, max_nodes=self.max_object_nodes)
            if not emitter.emitted:
                raise ParseError(NO_TABLES_FOUND, "the Tally export holds no masters or vouchers")
            replaced = getattr(_undecodable, "count", 0)
            if replaced:
                sink.warnings.append(
                    f"{replaced:,} bytes could not be read as text in the file's encoding and were replaced"
                )
            for table in sink.extracted(locate):
                if company:
                    meta = replace(
                        table.meta, locator={**table.meta.locator, "company": company[:MAX_LOCATOR]}
                    )
                    table = ExtractedTable(meta, table.batches)
                yield table


__all__ = ["Record", "TallyParser", "json_record", "restore", "shield", "xml_record"]
