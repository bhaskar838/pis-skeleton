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

**A bundle** (``tally-bundle``, ADR-0163) is one read of a company over the Bridge: a ZIP of the exports Tally
answered with, masters and the Day Book month by month. All of them are read as one export, in the order of their
names, so groups come before ledgers and a table holds every month's rows. As the next read brings the same tables
again, each keeps one name (``vouchers``, ``vouchers-ledger_entries``) and its rows a key, ``_key``, that is the same
every time:

* an object's is Tally's own ``GUID``, or its name when the export has none (Tally's names are unique by kind);
* a list item's is its owner's, the list and its place in it (``<guid>/ledgerentries/2``), and ``_parent_key`` is the
  owner's. The place counts both names of one list together, so a voucher seen in the other view keeps its lines' keys;
* a ledger's ``_group`` is the nearest of Tally's own 28 groups it sits under, by its original English name: a business
  names groups of its own beneath them, and may rename Tally's.

An object that comes twice (masters sent along with vouchers; a voucher whose date changed between two months'
exports) is kept once.

Rows locate as ``object=12`` (the twelfth object in the file) and, in child tables,
``object=12,path=ledgerentries[2]/billallocations[1]`` (1-based, in the file's order); in a bundle the member comes
first, ``file=vouchers-2024-04.xml,object=12``. One object is held in memory
at a time; limits: nesting depth, elements per object, tables and columns. XML goes through defusedxml
(``UNSAFE_XML`` for entity declarations and external references).
"""

from __future__ import annotations

import codecs
import hashlib
import io
import re
import tempfile
import threading
import zipfile
import zlib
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
from parse_worker.formats.bronze import MAX_DATASET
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
from parse_worker.sniff import BytesSource, sniff

MAX_OBJECT_NODES = (
    1_000_000  # elements (XML) or JSON values in one object: one object is held in memory at a time
)
SAMPLE_BYTES = 64 * 1024  # start of an XML file that decides its encoding when it has no byte-order mark
BUNDLE = "tally-bundle"
MEMBER = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}\.xml$")  # as DCS names them
MAX_MEMBERS = 3_000  # a job's answer has at most 2,000 parts
# What a bundle may unpack into: Tally's XML packs 20 to 70 times smaller, and a bomb a thousand times.
MAX_RATIO, RATIO_FREE_BYTES = 400, 64 << 20
LIST = ".list"
LIST_COLUMN = "_list"
KEY_COLUMN = "_key"
PARENT_KEY_COLUMN = "_parent_key"
GROUP_COLUMN = "_group"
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
    "employee": "employees",  # a cost centre of the payroll's (``kind_of``)
    "employeegroup": "employee groups",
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
# The groups every Tally company has, 15 of them primary; ``RESERVEDNAME`` keeps the name when a business renames one.
RESERVED_GROUPS = frozenset(
    {
        "Bank Accounts",
        "Bank OD A/c",
        "Branch / Divisions",
        "Capital Account",
        "Cash-in-Hand",
        "Current Assets",
        "Current Liabilities",
        "Deposits (Asset)",
        "Direct Expenses",
        "Direct Incomes",
        "Duties & Taxes",
        "Fixed Assets",
        "Indirect Expenses",
        "Indirect Incomes",
        "Investments",
        "Loans & Advances (Asset)",
        "Loans (Liability)",
        "Misc. Expenses (ASSET)",
        "Provisions",
        "Purchase Accounts",
        "Reserves & Surplus",
        "Sales Accounts",
        "Secured Loans",
        "Stock-in-Hand",
        "Sundry Creditors",
        "Sundry Debtors",
        "Suspense A/c",
        "Unsecured Loans",
    }
)
_GROUP_NAMES = {name.casefold(): name for name in RESERVED_GROUPS}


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


def kind_of(kind: str, record: Record) -> str:
    """What an object is a table of. Tally's payroll keeps every employee, with their PAN and bank account, and every
    group of employees as a cost centre that says so: people are never rows of the business's cost centres (ADR-0165).
    """
    if kind == "costcentre":
        for flag, people in (("isemployeegroup", "employeegroup"), ("forpayroll", "employee")):
            if record.values.get(flag, "").strip().lower() in ("yes", "true"):
                return people
    return kind


# ---------------------------------------------------------------------------------------------------- output
class Emitter:
    """Writes objects and their list items to the sink: an object's row, then its items' rows, depth first. ``keys``
    (a bundle's) says what tells each row apart; without them the rows are as the file has them."""

    def __init__(self, sink: Sink, keys: Keys | None = None) -> None:
        self.sink = sink
        self.keys = keys
        self.member = ""  # the bundle's file being read: the first step of every row's path
        self.objects = 0  # objects seen, empty ones included: the ``object=`` locator counts them all
        self.emitted = 0

    def object(self, kind: str, record: Record) -> None:
        self.objects += 1
        if record.empty:
            return
        key = ""
        extra: dict[str, str] = {}
        if self.keys is not None:
            key = self.keys.of(kind, record)
            if key and self.keys.again(kind, key):
                return
            extra = self.keys.columns(kind, key, record)
        made = kind_of(kind, record)
        table = self.sink.table((made,), OBJECT_TABLES.get(made, made), kind, None)
        self._emit(table, record, None, self.member, None, key, extra)
        self.emitted += 1

    def _emit(
        self,
        table: _Table,
        record: Record,
        parent: _Row | None,
        path: str,
        list_name: str | None,
        key: str,
        extra: dict[str, str],
    ) -> None:
        row = self.sink.open_row(table, parent, self.objects, path)
        for column, value in extra.items():
            self.sink.set(row, column, value)
        if list_name in SYNONYMS:
            self.sink.set(row, LIST_COLUMN, list_name)
        for column, value in record.values.items():
            self.sink.set(row, column, value)
        self.sink.close_row(row)
        self._lists(table, row, record, path, (), key, key)

    def _lists(
        self,
        owner: _Table,
        row: _Row,
        record: Record,
        path: str,
        via: tuple[str, ...],
        parent_key: str,
        place: str,
    ) -> None:
        """The list items of ``record`` as rows of child tables of ``owner``. An item that holds only lists has no
        row (a table without columns is not handed out, and its children would lose their parent): its lists hang
        from ``row``, and the locator path still names it, as the keys do (``place``)."""
        nth: Counter[str] = Counter()
        for name, index, item in record.lists:
            canonical = CANONICAL.get(name, name)
            nth[canonical] += 1
            step = f"{name}[{index}]"
            here = f"{path}/{step}" if path else step
            key = f"{place}/{canonical}/{nth[canonical]}" if parent_key else ""
            if not item.values:
                self._lists(owner, row, item, here, (*via, canonical), parent_key, key)
                continue
            chain = (*via, canonical)
            base = owner.key if isinstance(owner.key, tuple) else (owner.key,)  # always a tuple here
            child = self.sink.table(
                (*base, *(("via", v) for v in via), canonical),
                " / ".join([owner.name, *(LIST_TABLES.get(c, c) for c in chain)]),
                "/".join([owner.path, *chain]),
                owner,
            )
            extra = {KEY_COLUMN: key, PARENT_KEY_COLUMN: parent_key} if key else {}
            self._emit(child, item, row, here, name, key, extra)


def locate(index: int, path: str) -> str:
    return row_locator(object=index, path=path) if path else row_locator(object=index)


def locate_in_bundle(index: int, path: str) -> str:
    member, _, rest = path.partition("/")
    return row_locator(file=member, object=index, **({"path": rest} if rest else {}))


@dataclass
class Keys:
    """What tells a bundle's rows apart, and what a ledger's group is one of. Groups are read before ledgers."""

    seen: set[bytes] = field(default_factory=set)  # every object's kind and key, hashed: 16 bytes each
    groups: dict[str, tuple[str, str]] = field(
        default_factory=dict
    )  # folded name -> its reserved name, its parent

    def of(self, kind: str, record: Record) -> str:
        """An object's key; empty when the export gives it neither a GUID nor a name."""
        for column in ("guid", "@name", "name", "@remoteid"):
            value = record.values.get(column, "").strip()
            if value:
                return value
        return ""

    def again(self, kind: str, key: str) -> bool:
        mark = hashlib.blake2b(f"{kind}\x1f{key}".encode(errors="surrogatepass"), digest_size=16).digest()
        if mark in self.seen:
            return True
        self.seen.add(mark)
        return False

    def columns(self, kind: str, key: str, record: Record) -> dict[str, str]:
        found = {KEY_COLUMN: key} if key else {}
        parent = record.values.get("parent", "").strip()
        if kind == "group":
            name = record.values.get("@name", "").strip()
            self.groups[name.casefold()] = (record.values.get("@reservedname", "").strip() or name, parent)
        elif kind == "ledger" and (group := self.reserved(parent)):
            found[GROUP_COLUMN] = group
        return found

    def reserved(self, name: str) -> str | None:
        """The nearest of Tally's own groups at or above ``name``; None under a primary group of the business's own."""
        passed: set[str] = set()
        while name and (folded := name.casefold()) not in passed:
            passed.add(folded)
            reserved, parent = self.groups.get(folded, (name, ""))
            if found := _GROUP_NAMES.get(reserved.casefold()):
                return found
            name = parent
        return None


_SLUG = re.compile(r"[^a-z0-9]+")


def dataset_of(name: str) -> str:
    """A bundle's table as a dataset: ``vouchers / ledger entries`` is ``vouchers-ledger_entries``. A part that loses
    a character (``udf:route``) is told apart from one that does not by a hash of what it was."""
    parts = []
    for part in name.split(" / "):
        slug = _SLUG.sub("_", part.lower()).strip("_")
        if slug.replace("_", " ") != part or not slug[:1].isalpha():
            slug = f"{slug}_x{hashlib.sha256(part.encode(errors='surrogatepass')).hexdigest()[:8]}".strip("_")
            slug = slug if slug[0].isalpha() else f"x_{slug}"
        parts.append(slug)
    whole = "-".join(parts)
    if len(whole) > MAX_DATASET:
        whole = f"{whole[: MAX_DATASET - 10].rstrip('_-')}_x{hashlib.sha256(name.encode()).hexdigest()[:8]}"
    return whole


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
    with path.open("rb") as fh:
        return encoding_of(fh.read(SAMPLE_BYTES), hint)


def encoding_of(head: bytes, hint: str | None) -> str:
    """The byte-order mark's encoding, else the declared one, else UTF-8 or the most likely code page. ``head``: the
    file's first ``SAMPLE_BYTES``."""
    if hint:
        return hint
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


Open = Callable[[], IO[bytes]]


def read_xml(
    opened: Open, hint: str | None, emitter: Emitter, *, max_depth: int, max_nodes: int
) -> str | None:
    """Every object of the file ``opened`` opens, in order; returns the company the export names, if any."""
    company: str | None = None
    with opened() as raw:
        encoding = encoding_of(raw.read(SAMPLE_BYTES), hint)
    stack: list[Element] = []
    container: int | None = None  # stack depth of the TALLYMESSAGE (or COLLECTION) being read
    nodes = 0
    with opened() as raw:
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
_DAMAGED = (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, NotImplementedError, EOFError, RuntimeError)


def read_bundle(source: ParseSource, emitter: Emitter, *, max_depth: int, max_nodes: int) -> str | None:
    """Every member's objects, the members in the order of their names; all of one company. DCS wrote the ZIP, but the
    file is judged as any other: only members named as DCS names them, and none that is not Tally's XML."""
    company: str | None = None
    try:
        with zipfile.ZipFile(source.path) as bundle:
            names = [i.filename for i in bundle.infolist() if i.filename != "mimetype"]
            unpacked = sum(i.file_size for i in bundle.infolist())  # a member is read no further than it says
            if unpacked > max(MAX_RATIO * source.path.stat().st_size, RATIO_FREE_BYTES):
                raise ParseError(
                    STRUCTURE_TOO_COMPLEX, "a Tally bundle unpacks into far more than Tally writes"
                )
            if len(names) > MAX_MEMBERS:
                raise ParseError(STRUCTURE_TOO_COMPLEX, f"a Tally bundle has more than {MAX_MEMBERS:,} files")
            if len(set(names)) != len(names) or not all(MEMBER.fullmatch(name) for name in names):
                raise ParseError(CORRUPT_FILE, "a file in the Tally bundle is not one DCS put there")
            for name in sorted(names):
                emitter.member, emitter.objects = name, 0

                def opened(member: str = name) -> IO[bytes]:
                    return bundle.open(member)

                with opened() as raw:  # Tally's answers are UTF-16, some without a byte-order mark
                    hint = sniff(BytesSource(raw.read(SAMPLE_BYTES)), "xml").encoding
                said = read_xml(opened, hint, emitter, max_depth=max_depth, max_nodes=max_nodes)
                if company is None:
                    company = said
                elif said is not None and said != company:
                    raise ParseError(CORRUPT_FILE, "the files of a Tally bundle are of different companies")
    except _DAMAGED:
        raise ParseError(CORRUPT_FILE, "the Tally bundle is damaged") from None
    return company


@dataclass
class TallyParser:
    name: str = "tally"
    version: str = "1"
    formats: frozenset[str] = frozenset({"tally-xml", "tally-json", BUNDLE})
    max_depth: int = MAX_DEPTH
    max_tables: int = MAX_TABLES
    max_columns: int = MAX_COLUMNS
    max_object_nodes: int = MAX_OBJECT_NODES

    def detect(self, sniff: SniffResult) -> float:
        return 0.9 if sniff.format in self.formats else 0.0

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        with tempfile.TemporaryDirectory(dir=source.path.parent, prefix="tally-") as work:
            sink = Sink(Path(work), max_tables=self.max_tables, max_columns=self.max_columns)
            bundled = source.sniff.format == BUNDLE
            emitter = Emitter(sink, Keys() if bundled else None)
            _undecodable.count = 0
            depth, nodes = self.max_depth, self.max_object_nodes
            if bundled:
                company = read_bundle(source, emitter, max_depth=depth, max_nodes=nodes)
            elif source.sniff.format == "tally-json":
                company = read_json(source, emitter, max_depth=depth, max_nodes=nodes)
            else:
                company = read_xml(
                    lambda: source.path.open("rb"),
                    source.sniff.encoding,
                    emitter,
                    max_depth=depth,
                    max_nodes=nodes,
                )
            if not emitter.emitted:
                raise ParseError(NO_TABLES_FOUND, "the Tally export holds no masters or vouchers")
            replaced = getattr(_undecodable, "count", 0)
            if replaced:
                sink.warnings.append(
                    f"{replaced:,} bytes could not be read as text in the file's encoding and were replaced"
                )
            for table in sink.extracted(locate_in_bundle if bundled else locate):
                meta = table.meta
                if company:
                    meta = replace(meta, locator={**meta.locator, "company": company[:MAX_LOCATOR]})
                if bundled:
                    key = [KEY_COLUMN] if KEY_COLUMN in meta.columns else []
                    meta = replace(meta, dataset=dataset_of(meta.name), key=key)
                yield ExtractedTable(meta, table.batches)


__all__ = ["Record", "TallyParser", "json_record", "restore", "shield", "xml_record"]
