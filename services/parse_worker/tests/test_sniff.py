"""Magic-byte sniffing (P1-T2b): containers, binary signatures, text formats, and the range reader under it."""

from __future__ import annotations

import io
import struct
import zipfile

import pytest

from parse_worker.sniff import (
    BLOCK,
    MIME,
    BudgetExceededError,
    BytesSource,
    RangeFile,
    extension_of,
    sniff,
)
from parse_worker.testing import make_cfb


def kind(data: bytes, ext: str | None = None) -> tuple[str, list[str]]:
    result = sniff(BytesSource(data), ext)
    assert result.mime == MIME[result.format]
    return result.format, result.flags


def make_zip(names: dict[str, bytes], *, first: tuple[str, bytes] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        if first is not None:  # ODF: an uncompressed "mimetype" entry comes first
            zf.writestr(zipfile.ZipInfo(first[0]), first[1], compress_type=zipfile.ZIP_STORED)
        for name, data in names.items():
            zf.writestr(name, data)
    return buf.getvalue()


def mark_encrypted(data: bytes) -> bytes:
    """Sets the "encrypted" flag bit in every local and central header (zipfile cannot write encrypted entries)."""
    out = bytearray(data)
    for sig, flag_at in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        pos = out.find(sig)
        while pos != -1:
            out[pos + flag_at] |= 0x1
            pos = out.find(sig, pos + 4)
    return bytes(out)


OOXML = {"[Content_Types].xml": b"<Types/>", "_rels/.rels": b"<Relationships/>"}


# ----------------------------------------------------------------------------------------------------- ZIP
@pytest.mark.parametrize(
    ("parts", "expected"),
    [
        ({"xl/workbook.xml": b"<w/>", "xl/worksheets/sheet1.xml": b"<s/>"}, ("xlsx", [])),
        ({"xl/workbook.xml": b"<w/>", "xl/vbaProject.bin": b"vba"}, ("xlsx", ["macros"])),
        ({"xl/workbook.bin": b"\x00"}, ("xlsb", [])),
        ({"word/document.xml": b"<d/>"}, ("docx", [])),
        ({"word/document.xml": b"<d/>", "word/vbaProject.bin": b"vba"}, ("docx", ["macros"])),
        ({"ppt/presentation.xml": b"<p/>"}, ("pptx", [])),
        ({"visio/document.xml": b"<v/>"}, ("zip", [])),
    ],
)
def test_ooxml_is_told_apart_by_its_parts(parts: dict[str, bytes], expected: tuple[str, list[str]]) -> None:
    assert kind(make_zip({**OOXML, **parts})) == expected


@pytest.mark.parametrize(
    ("mimetype", "expected"),
    [
        (b"application/vnd.oasis.opendocument.spreadsheet", "ods"),
        (b"application/vnd.oasis.opendocument.text", "odt"),
        (b"application/vnd.oasis.opendocument.presentation", "odp"),
        (b"application/epub+zip", "epub"),
        (b"application/vnd.oasis.opendocument.graphics", "zip"),
    ],
)
def test_odf_and_epub_by_mimetype_entry(mimetype: bytes, expected: str) -> None:
    assert kind(make_zip({"content.xml": b"<c/>"}, first=("mimetype", mimetype))) == (expected, [])


def test_other_zip_based_formats() -> None:
    assert kind(make_zip({"Index/Document.iwa": b"x", "Metadata/Properties.plist": b"x"})) == ("iwork", [])
    assert kind(make_zip({"model.xml": b"<m/>", "Origin.xml": b"<o/>", "Data/t/1.bcp": b"x"})) == (
        "bacpac",
        [],
    )
    assert kind(make_zip({"members.csv": b"id,name\n1,Ann\n"})) == ("zip", [])
    assert kind(make_zip({})) == ("zip", [])  # empty archive: just the end record


def test_encrypted_zip_is_flagged() -> None:
    assert kind(mark_encrypted(make_zip({"secret.csv": b"x"}))) == ("zip", ["encrypted"])
    ods = make_zip({"content.xml": b"<c/>"}, first=("mimetype", b"application/vnd.oasis.opendocument.text"))
    assert kind(mark_encrypted(ods)) == ("zip", ["encrypted"])  # its mimetype entry cannot be read


def test_a_broken_zip_is_flagged_corrupt() -> None:
    assert kind(b"PK\x03\x04" + b"\x14\x00" + bytes(40) + b"not really a zip") == ("zip", ["corrupt"])


def test_a_damaged_mimetype_entry_is_flagged_corrupt() -> None:
    # A deflated mimetype entry whose stream starts with a reserved block type: zlib.error, not a sniffer crash.
    data = bytearray(
        make_zip({"mimetype": b"application/vnd.oasis.opendocument.spreadsheet", "content.xml": b"<c/>"})
    )
    name_len, extra_len = struct.unpack_from("<HH", data, 26)
    data[30 + name_len + extra_len] = 0xFF
    assert kind(bytes(data)) == ("zip", ["corrupt"])


def test_zip_directory_beyond_the_budget_is_an_archive_not_an_error() -> None:
    data = make_zip({f"f{i:05}.csv": b"" for i in range(3000)})
    result = sniff(BytesSource(data), None, budget=96 * 1024)
    assert (result.format, result.flags) == ("zip", [])


def test_the_extension_never_overrides_the_bytes() -> None:
    result = sniff(BytesSource(make_zip({**OOXML, "word/document.xml": b"<d/>"})), ".csv")
    assert (result.format, result.extension) == ("docx", ".csv")


# ---------------------------------------------------------------------------------------------- OLE2 / CFB
BOF = struct.pack("<HH", 0x0809, 16) + bytes(16)
FILEPASS = struct.pack("<HH", 0x002F, 6) + bytes(6)


def fib(flags: int) -> bytes:
    return struct.pack("<HHHHHH", 0xA5EC, 0xC1, 0, 0, 0, flags) + bytes(20)


@pytest.mark.parametrize(
    ("streams", "storages", "expected"),
    [
        ({"Workbook": BOF + bytes(5000)}, (), ("xls", [])),  # regular sectors
        ({"Workbook": BOF + FILEPASS + bytes(5000)}, (), ("xls", ["encrypted"])),
        ({"Workbook": BOF + bytes(100)}, ("_VBA_PROJECT_CUR",), ("xls", ["macros"])),  # mini stream
        ({"Book": BOF + bytes(100)}, (), ("xls", [])),  # BIFF5
        ({"WordDocument": fib(0) + bytes(5000)}, (), ("doc", [])),
        ({"WordDocument": fib(0x0100) + bytes(100)}, ("Macros",), ("doc", ["encrypted", "macros"])),
        ({"PowerPoint Document": bytes(100)}, (), ("ppt", [])),
        ({"__substg1.0_0037001F": b"S\x00u\x00b\x00", "__properties_version1.0": bytes(32)}, (), ("msg", [])),
        (
            {"EncryptionInfo": bytes(200), "EncryptedPackage": bytes(5000)},
            (),
            ("office-encrypted", ["encrypted"]),
        ),
        ({"Contents": bytes(10)}, (), ("ole", [])),
        ({}, (), ("ole", [])),
    ],
)
def test_ole2_containers(
    streams: dict[str, bytes], storages: tuple[str, ...], expected: tuple[str, list[str]]
) -> None:
    assert kind(make_cfb(streams, storages)) == expected


def test_a_broken_ole2_file_is_flagged_corrupt() -> None:
    assert kind(bytes.fromhex("d0cf11e0a1b11ae1") + bytes(600)) == ("ole", ["corrupt"])


def test_a_short_workbook_stream_is_not_encrypted() -> None:
    assert kind(make_cfb({"Workbook": b"\x09\x08"})) == ("xls", [])
    assert kind(make_cfb({"Workbook": struct.pack("<HH", 0x0809, 60) + bytes(10)})) == ("xls", [])
    assert kind(make_cfb({"WordDocument": b"\x00\x00" + bytes(30)})) == ("doc", [])


# -------------------------------------------------------------------------------------- binary signatures
def dbf_header(fields: int = 2, records: int = 1, record_len: int = 11) -> bytes:
    header_len = 32 + 32 * fields + 1
    head = bytes([0x03, 124, 12, 3]) + struct.pack("<IHH", records, header_len, record_len) + bytes(20)
    for i in range(fields):
        head += f"F{i}".encode().ljust(11, b"\x00") + b"C" + bytes(20)
    return head + b"\x0d" + b" " * (records * record_len) + b"\x1a"


def tar_block() -> bytes:
    block = bytearray(512)
    block[0:9] = b"hello.csv"
    block[257:263] = b"ustar\x00"
    return bytes(block) + bytes(512)


def bmp(size: int = 70) -> bytes:
    return b"BM" + struct.pack("<I", size) + bytes(size - 6)


def pe() -> bytes:
    head = bytearray(256)
    head[0:2] = b"MZ"
    head[0x3C:0x40] = struct.pack("<I", 0x80)
    head[0x80:0x84] = b"PE\x00\x00"
    return bytes(head)


BIN = bytes(range(256))  # a binary tail after an ASCII magic


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"PAR1\x15\x04\x15" + BIN, "parquet"),
        (b"Obj\x01\x04\x14avro.schema" + BIN, "avro"),
        (b"ORC\x0a\x06" + BIN, "orc"),
        (b"ARROW1\x00\x00" + BIN, "arrow"),
        (b"FEA1\x00" + BIN, "feather"),
        (b"SQLite format 3\x00" + BIN, "sqlite"),
        (b"\x00\x01\x00\x00Standard Jet DB\x00" + BIN, "mdb"),
        (b"\x00\x01\x00\x00Standard ACE DB\x00" + BIN, "accdb"),
        (b"$FL2@(#) SPSS DATA FILE".ljust(64, b" ") + struct.pack("<i", 2) + BIN, "sav"),
        (b"$FL3@(#) SPSS DATA FILE".ljust(64, b" ") + struct.pack("<i", 3) + BIN, "sav"),
        (bytes(12) + bytes.fromhex("c2ea8160b31411cfbd92080009c7318c181f1011") + BIN, "sas7bdat"),
        (b"HEADER RECORD*******LIBRARY HEADER RECORD!!!!!!!000000000000000000000000000000  ", "xpt"),
        (b"<stata_dta><header><release>118</release>", "dta"),
        (bytes([114, 2, 1, 0]) + BIN, "dta"),
        (b"PGDMP\x01\x0e\x00\x04\x08\x08\x01" + BIN, "pgdump"),
        (b"TAPE\x00\x00\x00\x00" + BIN, "mssql-bak"),
        (b"MSSQLBAK\x02\x00\x00\x00\x03\x00\x00\x00" + BIN, "mssql-bak"),  # compressed or encrypted (2025)
        (b"!BDN\x12\x34\x56\x78SM" + BIN, "pst"),
        (b"\x89PNG\r\n\x1a\n" + BIN, "png"),
        (b"\xff\xd8\xff\xe0\x00\x10JFIF" + BIN, "jpeg"),
        (b"II*\x00" + BIN, "tiff"),
        (b"MM\x00*" + BIN, "tiff"),
        (b"GIF89a" + BIN, "gif"),
        (b"\x1f\x8b\x08\x00" + BIN, "gzip"),
        (b"BZh91AY&SY" + BIN, "bzip2"),
        (b"\xfd7zXZ\x00" + BIN, "xz"),
        (b"\x28\xb5\x2f\xfd" + BIN, "zstd"),
        (b"7z\xbc\xaf\x27\x1c\x00\x04" + bytes(24) + BIN, "7z"),  # an empty archive (next header size 0)
        (b"Rar!\x1a\x07\x01\x00" + BIN, "rar"),
        (tar_block(), "tar"),
        (b"\x00\x00\x00\x18ftypheic" + BIN, "heic"),
        (b"\x00\x00\x00\x1cftypavif" + BIN, "avif"),
        (b"\x00\x00\x00\x18ftypisom" + BIN, "media"),
        (b"RIFF\x24\x00\x00\x00WEBPVP8 " + BIN, "webp"),
        (b"RIFF\x24\x00\x00\x00WAVEfmt " + BIN, "media"),
        (bmp(), "bmp"),
        (b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n" + BIN, "pdf"),
        (b"\r\n\r\njunk before %PDF-1.4\n" + BIN, "pdf"),
        (pe(), "executable"),
        (b"MZ\x90\x00\x03" + bytes(80), "executable"),
        (b"\x7fELF\x02\x01\x01" + BIN, "executable"),
        (b"\xcf\xfa\xed\xfe" + BIN, "executable"),
        (b"\xca\xfe\xba\xbe" + BIN, "executable"),
        (dbf_header(), "dbf"),
    ],
)
def test_binary_signatures(data: bytes, expected: str) -> None:
    assert kind(data) == (expected, [])


def test_a_7z_whose_end_header_lies_beyond_the_file_is_corrupt() -> None:
    head = b"7z\xbc\xaf\x27\x1c\x00\x04" + bytes(4) + struct.pack("<QQ", 10_000, 100) + bytes(4)
    assert kind(head + BIN) == ("7z", ["corrupt"])  # truncated, or one volume of a split archive
    assert kind(b"7z\xbc\xaf\x27\x1c\x00\x04") == ("7z", ["corrupt"])  # not even a start header


@pytest.mark.parametrize(
    "data",
    [
        b"PAR1,name\nA,1\n",
        b"ORCID,name\n0000-0001,Ann\n",
        b"TAPE_ID,label\n1,Backup\n",
        b"PGDMPS are listed below\n",
        b"MZ,ID,Name\n1,2,3\n",
        b"BM,total\n1,2\n",
    ],
)
def test_ascii_magic_followed_by_text_is_text(data: bytes) -> None:
    assert kind(data) == ("text", [])


def test_dbf_needs_a_consistent_header() -> None:
    good = dbf_header()
    assert kind(good) == ("dbf", [])
    no_terminator = good.replace(b"\x0d", b"\x00", 1)
    assert kind(no_terminator)[0] == "binary"
    bad_type = bytearray(good)
    bad_type[32 + 11] = ord("Z")
    assert kind(bytes(bad_type))[0] == "binary"
    too_many_records = good[:4] + struct.pack("<I", 10_000) + good[8:]
    assert kind(too_many_records)[0] == "binary"
    bad_month = good[:2] + b"\x0d" + good[3:]
    assert kind(bad_month)[0] == "binary"


# ------------------------------------------------------------------------------------------------------- text
@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"id,name\n1,Ann\n", "text"),
        (b"id\tname\n1\tAnn\n", "text"),
        ("caf\u00e9;prix\n1;2\n".encode("cp1252"), "text"),
        ("\u540d\u524d,\u5e74\u9f62\n\u7530\u4e2d,30\n".encode("shift_jis"), "text"),
        (b'{\n  "members": [\n    {"id": 1}\n  ]\n}\n', "json"),
        (b'[{"id": 1}, {"id": 2}]', "json"),
        (b'{"id": 1}', "json"),
        (b'{"id": 1}\n{"id": 2}\n{"id": 3}\n', "ndjson"),
        (b'{"id": 1}\n{"id": 2}\nnot json\n{"id": 4}\n', "ndjson"),  # one bad line: still JSON Lines
        (b'{"id": 1}\nnope\nnot json\n{"id": 4}\n', "json"),
        (b'{\n  "id": 1,\n  "b": 2\n}\n', "json"),
        (b'{"id": 1}\n{"id": 2, broken\n{"id": 3}\n', "json"),
        (b'{"static_variables": [], "tallymessage": [{"metadata": {"type": "Ledger"}}]}', "tally-json"),
        (b'{\n  "TallyMessage": []\n}', "tally-json"),
        (b'<?xml version="1.0"?>\n<members><m id="1"/></members>', "xml"),
        (b"<members><m id='1'/></members>", "xml"),
        (b"OFXHEADER:100\nDATA:OFXSGML\nVERSION:102\n\n<OFX>", "ofx"),
        (b'<?xml version="1.0"?>\n<?OFX OFXHEADER="200" VERSION="211"?>\n<OFX>', "ofx"),
        (
            b'<?xml version="1.0"?><Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02">',
            "camt053",
        ),
        (b"<ENVELOPE>\n<HEADER><TALLYREQUEST>Import Data</TALLYREQUEST></HEADER>", "tally-xml"),
        (b"<!DOCTYPE html>\n<html><body><table></table></body></html>", "html"),
        (b"<html xmlns:x='urn:schemas-microsoft-com:office:excel'><body>", "html"),
        (b'<?xml version="1.0"?>\n<?mso-application progid="Excel.Sheet"?>\n<Workbook>', "spreadsheetml"),
        (b"{\\rtf1\\ansi\\deff0 {\\fonttbl}}", "rtf"),
        (b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Ann\r\nEND:VCARD\r\n", "vcard"),
        (b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n", "icalendar"),
        (
            b"Return-Path: <a@example.com>\nReceived: from mx\n by mx2\nFrom: A <a@example.com>\n"
            b"To: b@example.com\nSubject: Report\n\nBody",
            "eml",
        ),
        (b"From: a@example.com\nTo: b@example.com\nSubject: hi\n\nBody", "text"),  # no trace headers
        (b"From a@example.com Thu Dec  3 10:00:00 2026\nFrom: a@example.com\n\nBody\n", "mbox"),
        (b"!Type:Bank\nD12/03/2026\nT-120.00\n^\n", "qif"),
        (b"!TRNS\tTRNSID\tTRNSTYPE\tDATE\n!SPL\tSPLID\n", "iif"),
        (b":20:STMT001\n:25:12345678/0001\n:28C:1/1\n:60F:C261201INR1000,00\n", "mt940"),
        (b"{1:F01BANKINBBAXXX0000000000}{2:O9401200261203BANKINBBAXXX}{4:\n:20:X\n-}", "mt940"),
        (b"-- MySQL dump 10.13  Distrib 8.0.36\n--\n-- Host: localhost\n", "sql"),
        (b"--\n-- PostgreSQL database dump\n--\n\nSET statement_timeout = 0;\n", "sql"),
        (
            b"-- tables\n/* members */\nCREATE TABLE members (id int);\nINSERT INTO members VALUES (1);\n",
            "sql",
        ),
        (b"%YAML 1.2\n---\nmembers: []\n", "yaml"),
        (b"---\nmembers:\n  - id: 1\n", "yaml"),
        (b"#!/bin/sh\necho hi\n", "script"),
    ],
)
def test_text_formats(data: bytes, expected: str) -> None:
    assert kind(data) == (expected, [])


@pytest.mark.parametrize(
    ("data", "ext", "expected"),
    [
        (b"members:\n  - id: 1\n", ".yaml", "yaml"),
        (b"members:\n  - id: 1\n", ".yml", "yaml"),
        (b"members:\n  - id: 1\n", ".txt", "text"),
        (b"select 1;\n", ".sql", "sql"),
        (b"2026-12-03 10:00:00 INFO started\n", ".log", "log"),
        (b"       01  MEMBER-REC.\n           05  ID  PIC 9(5).\n", ".cpy", "copybook"),
        (b'{"id": 1}', ".yaml", "json"),  # content wins over the extension
        (b"id,name\n1,Ann\n", ".xlsx", "text"),  # a renamed CSV is still text
    ],
)
def test_extension_only_chooses_among_plain_text_formats(data: bytes, ext: str, expected: str) -> None:
    assert kind(data, ext) == (expected, [])


@pytest.mark.parametrize(
    ("data", "encoding"),
    [
        (b"\xef\xbb\xbfid,name\n1,Ann\n", "utf-8-sig"),
        (
            "id,name\n1,\u00c5sa\n".encode("utf-16"),
            "utf-16-le",
        ),  # BOM, little-endian on every platform we run
        ("id,name\n1,Ann\n2,Bob\n".encode("utf-16-le"), "utf-16-le"),
        ("id,name\n1,Ann\n2,Bob\n".encode("utf-16-be"), "utf-16-be"),
        (b"\xfe\xff" + "id,name\n".encode("utf-16-be"), "utf-16-be"),
        (b"\xff\xfe\x00\x00" + "id,name\n".encode("utf-32-le"), "utf-32-le"),
        (b"\x00\x00\xfe\xff" + "id,name\n".encode("utf-32-be"), "utf-32-be"),
    ],
)
def test_text_encodings_from_bom_or_byte_pattern(data: bytes, encoding: str) -> None:
    result = sniff(BytesSource(data))
    assert (result.format, result.encoding) == ("text", encoding)


def test_utf16_json_is_still_json() -> None:
    result = sniff(BytesSource('\ufeff{"id": 1}'.encode("utf-16-le")))
    assert (result.format, result.encoding) == ("json", "utf-16-le")


def test_ebcdic_text_is_recognised() -> None:
    record = "00001ANN SMITH           MUMBAI      0001234500".encode("cp037")
    assert kind(record * 40) == ("ebcdic-text", [])


@pytest.mark.parametrize(
    "data",
    [
        bytes(range(256)) * 4,  # NUL bytes
        b"\x01\x02\x03\x04\x05\x06\x07\x08" * 64,  # control bytes
        b"id,name\n\x00\x00\x00\n",
    ],
)
def test_unknown_binary(data: bytes) -> None:
    assert kind(data) == ("binary", [])


def test_empty_file() -> None:
    assert kind(b"", ".csv") == ("empty", [])


def test_every_format_has_a_mime_type() -> None:
    assert all(MIME.values())


# ---------------------------------------------------------------------------------------- extension, reader
@pytest.mark.parametrize(
    ("name", "ext"),
    [
        ("Members.XLSX", ".xlsx"),
        ("a/b/backup.tar.gz", ".gz"),
        ("C:\\Users\\ann\\data.csv", ".csv"),
        (".bashrc", None),
        ("README", None),
        ("weird.e x", None),
        ("report.verylongextension123", None),
        (None, None),
        ("", None),
    ],
)
def test_extension_of(name: str | None, ext: str | None) -> None:
    assert extension_of(name) == ext


class CountingSource(BytesSource):
    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.reads: list[tuple[int, int]] = []

    def read_at(self, offset: int, length: int) -> bytes:
        self.reads.append((offset, length))
        return super().read_at(offset, length)


def test_range_file_caches_blocks_and_reads_runs_in_one_request() -> None:
    data = bytes(range(256)) * 1024  # 256 KiB
    src = CountingSource(data)
    f = RangeFile(src)
    assert f.read_at(10, 20) == data[10:30]
    assert f.read_at(BLOCK - 5, 10) == data[BLOCK - 5 : BLOCK + 5]  # block 0 cached, block 1 fetched
    assert f.read_at(0, 3 * BLOCK) == data[: 3 * BLOCK]  # blocks 0-1 cached, block 2 fetched
    assert src.reads == [(0, BLOCK), (BLOCK, BLOCK), (2 * BLOCK, BLOCK)]
    assert f.read_at(len(data) - 3, 10) == data[-3:]
    assert f.read_at(len(data) + 5, 10) == b""


def test_range_file_is_a_seekable_file() -> None:
    data = b"0123456789" * 10
    f = RangeFile(BytesSource(data))
    assert (f.readable(), f.seekable(), f.size) == (True, True, 100)
    assert f.seek(-4, io.SEEK_END) == 96 and f.read(10) == b"6789"
    assert f.seek(10) == 10 and f.read(3) == b"012" and f.tell() == 13
    assert f.seek(2, io.SEEK_CUR) == 15 and f.read(2) == b"56"
    with pytest.raises(OSError, match="negative"):
        f.seek(-1)


def test_large_reads_bypass_the_cache_and_count_against_the_budget() -> None:
    data = bytes(3 * 1024 * 1024)
    src = CountingSource(data)
    f = RangeFile(src, budget=2 * 1024 * 1024)
    assert len(f.read_at(0, 1024 * 1024)) == 1024 * 1024
    assert src.reads == [(0, 1024 * 1024)]
    with pytest.raises(BudgetExceededError):
        f.read_at(1024 * 1024, 1024 * 1024 + 1)
    assert f.fetched == 1024 * 1024
