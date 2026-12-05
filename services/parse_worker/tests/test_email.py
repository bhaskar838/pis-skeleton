"""E-mail files (P1-T7c, ADR-0032): a messages table of headers only, attachments as archive members, Outlook
``.msg`` through olefile and ``.pst`` through readpst (a stand-in here: there is no PST writer to make samples)."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest

from parse_worker.contracts import (
    ARCHIVE,
    ARCHIVE_LIMIT_EXCEEDED,
    CORRUPT_FILE,
    NO_TABLES_FOUND,
    UNSUPPORTED_FORMAT,
    SniffResult,
)
from parse_worker.formats import ParseError, ParseSource, default_registry
from parse_worker.formats import email as email_mod
from parse_worker.formats.archive import BYTES, ENTRIES, Expansion, Limits, expand
from parse_worker.formats.base import SOURCE_LOCATOR as LOC
from parse_worker.formats.email import COLUMNS, EmailParser, header_text, readpst_command
from parse_worker.pipeline import route_decision
from parse_worker.sniff import MIME, BytesSource, sniff
from parse_worker.testing import make_cfb, snapshot

PLENTY = Limits(entries=1000, bytes=1 << 30)
CSV = b"id,name\n1,Asha\n2,Ravi\n"
PDF = b"%PDF-1.4\n%%EOF\n"
VCF = b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Asha Rao\r\nEND:VCARD\r\n"


def message(subject: str = "Invoice 42", *, attach: bool = True) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = "Asha Rao <asha@example.in>"
    msg["To"] = "books@example.in, Ravi <ravi@example.in>"
    msg["Cc"] = "audit@example.in"
    msg["Subject"] = subject
    msg["Date"] = "Sat, 05 Dec 2026 10:00:00 +0530"
    msg["Message-ID"] = "<42@example.in>"
    msg.set_content("Please find the invoice attached.\n")
    if attach:
        msg.add_attachment(CSV, maintype="text", subtype="csv", filename="sales.csv")
        msg.add_attachment(PDF, maintype="application", subtype="pdf", filename="bill.pdf")
    return msg


def mbox(*messages: EmailMessage) -> bytes:
    out = b""
    for msg in messages:
        out += (
            b"From asha@example.in Sat Dec  5 10:00:00 2026\n"
            + msg.as_bytes().replace(b"\r\n", b"\n")
            + b"\n"
        )
    return out


def run_expand(tmp_path: Path, data: bytes, fmt: str, limits: Limits = PLENTY) -> tuple[Expansion, Path]:
    src = tmp_path / "input"
    src.write_bytes(data)
    out = tmp_path / "out"
    out.mkdir()
    return expand(src, fmt, out, limits), out


def contents(out: Path, expansion: Expansion) -> dict[str | None, bytes]:
    return {m.name: (out / m.file).read_bytes() for m in expansion.members if m.file}


def messages(tmp_path: Path, data: bytes, fmt: str) -> dict[str, Any]:
    path = tmp_path / f"mail.{fmt}"
    path.write_bytes(data)
    (table,) = snapshot(EmailParser().parse(ParseSource(path, SniffResult(fmt, MIME[fmt], fmt, None))))
    return table


def rows(table: dict[str, Any]) -> list[dict[str, Any]]:
    return [{k: v for k, v in r.items() if v is not None} for r in table["rows"]]


# --------------------------------------------------------------------------------------------------- headers
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("=?utf-8?b?4oK5IGludm9pY2U=?=", "₹ invoice"),
        ("=?iso-8859-1?q?M=FCller?= GmbH", "Müller GmbH"),
        ("Quarterly\r\n report", "Quarterly report"),
        ("a\x07b", "a�b"),
        ("=?x-unknown?q?abc?=", "=?x-unknown?q?abc?="),  # a charset Python lacks: kept as written
        ("  padded  ", "padded"),
    ],
)
def test_header_text(raw: str, expected: str) -> None:
    assert header_text(raw) == expected


# ---------------------------------------------------------------------------------------------- messages
def test_a_message_is_one_row_of_headers(tmp_path: Path) -> None:
    table = messages(tmp_path, message("₹ Invoice 42").as_bytes(), "eml")
    assert table["name"] == "messages"
    assert table["locator"] == {"content": "messages"}
    assert table["original_columns"] == COLUMNS
    assert rows(table) == [
        {
            "message_id": "<42@example.in>",
            "date": "Sat, 05 Dec 2026 10:00:00 +0530",
            "from": "Asha Rao <asha@example.in>",
            "to": "books@example.in, Ravi <ravi@example.in>",
            "cc": "audit@example.in",
            "subject": "₹ Invoice 42",
            "attachments": "2",
            "attachment_names": "sales.csv\nbill.pdf",
            LOC: "message=1",
        }
    ]


def test_raw_utf8_headers_and_repeated_headers(tmp_path: Path) -> None:
    data = (
        b"From: =?utf-8?q?Ravi_K=C3=BCmar?= <ravi@example.in>\r\n"
        b"Subject: Rechnung f\xc3\xbcr M\xc3\xa4rz\r\n"
        b"Received: x\r\nTo: a@example.in\r\nTo: b@example.in\r\n\r\nbody\r\n"
    )
    (row,) = rows(messages(tmp_path, data, "eml"))
    assert row["from"] == "Ravi Kümar <ravi@example.in>"
    assert row["subject"] == "Rechnung für März"
    assert row["to"] == "a@example.in\nb@example.in"
    assert row["attachments"] == "0"
    assert "attachment_names" not in row


def test_each_message_of_a_mailbox_is_a_row(tmp_path: Path) -> None:
    table = messages(tmp_path, mbox(message("First"), message("Second", attach=False)), "mbox")
    assert [(r["subject"], r["attachments"], r[LOC]) for r in rows(table)] == [
        ("First", "2", "message=1"),
        ("Second", "0", "message=2"),
    ]


def test_an_empty_mailbox_has_no_table(tmp_path: Path) -> None:
    path = tmp_path / "mail.mbox"
    path.write_bytes(b"")
    with pytest.raises(ParseError) as caught:
        list(EmailParser().parse(ParseSource(path, SniffResult("mbox", MIME["mbox"], "mbox", None))))
    assert caught.value.reason == NO_TABLES_FOUND


# ------------------------------------------------------------------------------------------- attachments
def test_attachments_are_members_and_bodies_are_not(tmp_path: Path) -> None:
    msg = message()
    msg.add_attachment(b"\x00\x01", maintype="application", subtype="octet-stream")  # no name
    msg.add_attachment(message("Forwarded", attach=False), filename="fwd.eml")  # an attached e-mail
    msg.add_attachment(b"x", maintype="text", subtype="plain", filename="../../etc/passwd")
    expansion, out = run_expand(tmp_path, msg.as_bytes(), "eml")
    found = contents(out, expansion)
    assert list(found) == ["sales.csv", "bill.pdf", "attachment 3.bin", "fwd.eml", ".._.._etc_passwd"]
    assert found["sales.csv"] == CSV
    assert found["bill.pdf"] == PDF
    assert b"Subject: Forwarded" in found["fwd.eml"]
    assert expansion.entries == 5
    assert not expansion.damaged


def test_a_message_without_attachments_has_no_members(tmp_path: Path) -> None:
    expansion, _ = run_expand(tmp_path, message(attach=False).as_bytes(), "eml")
    assert (expansion.members, expansion.entries) == ([], 0)


def test_mailbox_attachments_are_named_after_their_message(tmp_path: Path) -> None:
    data = mbox(message("First", attach=False), message("Second"))
    expansion, out = run_expand(tmp_path, data, "mbox")
    assert list(contents(out, expansion)) == ["message 2/sales.csv", "message 2/bill.pdf"]


@pytest.mark.parametrize(
    ("limits", "which"), [(Limits(entries=1, bytes=1 << 30), ENTRIES), (Limits(entries=10, bytes=10), BYTES)]
)
def test_attachments_count_against_the_archive_limits(tmp_path: Path, limits: Limits, which: str) -> None:
    with pytest.raises(ParseError) as caught:
        run_expand(tmp_path, message().as_bytes(), "eml", limits)
    assert (caught.value.reason, caught.value.detail) == (ARCHIVE_LIMIT_EXCEEDED, which)


# ---------------------------------------------------------------------------------------------- outlook msg
def utf16(text: str) -> bytes:
    return text.encode("utf-16-le")


def filetime(when: datetime) -> bytes:
    ticks = int((when - datetime(1601, 1, 1, tzinfo=UTC)).total_seconds()) * 10_000_000
    return ticks.to_bytes(8, "little")


def properties(header: int, systimes: dict[int, datetime]) -> bytes:
    out = bytes(header)
    for prop, when in systimes.items():
        out += ((prop << 16) | 0x0040).to_bytes(4, "little") + bytes(4) + filetime(when)
    return out


ATTACH = "__attach_version1.0_#{:08X}"


def outlook(*, transport: str | None = None, attachments: bool = True, embedded: bool = False) -> bytes:
    streams: dict[str, bytes] = {
        "__substg1.0_0037001F": utf16("Invoice 42"),
        "__substg1.0_0E04001F": utf16("Books; Ravi"),
        "__substg1.0_0C1A001F": utf16("Asha Rao"),
        "__substg1.0_5D01001F": utf16("asha@example.in"),
        "__substg1.0_1035001E": b"<42@example.in>\x00",  # an 8-bit string property
        "__properties_version1.0": properties(32, {0x0039: datetime(2026, 12, 5, 4, 30, tzinfo=UTC)}),
    }
    if transport is not None:
        streams["__substg1.0_007D001F"] = utf16(transport)
    storages: tuple[str, ...] = ()
    if attachments:
        first, second = ATTACH.format(0), ATTACH.format(1)
        streams |= {
            f"{first}/__substg1.0_3707001F": utf16("sales.csv"),
            f"{first}/__substg1.0_37010102": CSV,
            f"{first}/__properties_version1.0": bytes(8),
            f"{second}/__substg1.0_37010102": PDF,  # no name: from its content type
            f"{second}/__substg1.0_370E001F": utf16("application/pdf"),
        }
    if embedded:
        storages = (f"{ATTACH.format(2)}/__substg1.0_3701000D",)
        streams[f"{ATTACH.format(2)}/__substg1.0_3001001F"] = utf16("Re: Invoice")
    return make_cfb(streams, storages)


def test_an_outlook_message_without_transport_headers_reads_its_properties(tmp_path: Path) -> None:
    data = outlook()
    assert sniff(BytesSource(data)).format == "msg"
    (row,) = rows(messages(tmp_path, data, "msg"))
    assert row == {
        "message_id": "<42@example.in>",
        "date": "2026-12-05T04:30:00Z",
        "from": "Asha Rao <asha@example.in>",
        "to": "Books; Ravi",
        "subject": "Invoice 42",
        "attachments": "2",
        "attachment_names": "sales.csv\nattachment 2",
        LOC: "message=1",
    }


def test_an_outlook_message_with_transport_headers_reads_them(tmp_path: Path) -> None:
    headers = "From: Asha <asha@example.in>\r\nSubject: =?utf-8?q?R=C3=A9sum=C3=A9?=\r\nDate: Sat, 5 Dec 2026\r\n\r\n"
    (row,) = rows(messages(tmp_path, outlook(transport=headers, attachments=False), "msg"))
    assert (row["from"], row["subject"], row["date"], row["attachments"]) == (
        "Asha <asha@example.in>",
        "Résumé",
        "Sat, 5 Dec 2026",
        "0",
    )
    assert "to" not in row  # the transport headers are the message's headers: no MAPI fallback


def test_outlook_attachments_are_members_and_an_attached_outlook_item_is_refused(tmp_path: Path) -> None:
    expansion, out = run_expand(tmp_path, outlook(embedded=True), "msg")
    assert contents(out, expansion) == {"sales.csv": CSV, "attachment 2.pdf": PDF}
    assert [(m.name, m.refused) for m in expansion.members if m.refused] == [
        ("Re: Invoice", UNSUPPORTED_FORMAT)
    ]


@pytest.mark.parametrize("cut", [0, 1024])
def test_a_broken_outlook_message_is_corrupt(tmp_path: Path, cut: int) -> None:
    data = outlook()[:cut] if cut else b"not an OLE file at all"
    with pytest.raises(ParseError) as caught:
        run_expand(tmp_path, data, "msg")
    assert caught.value.reason == CORRUPT_FILE


# ------------------------------------------------------------------------------------------------- pst
FAKE_READPST = """
import pathlib, sys, time
out, mode = pathlib.Path(sys.argv[1]), sys.argv[2]
if mode == "slow":
    time.sleep(30)
if mode in ("ok", "partial"):
    (out / "Inbox").mkdir()
    (out / "Inbox" / "mbox").write_bytes(pathlib.Path(sys.argv[3]).read_bytes())
    (out / "Contacts").mkdir()
    (out / "Contacts" / "contacts").write_bytes(b"BEGIN:VCARD\\r\\nFN:Asha\\r\\nEND:VCARD\\r\\n")
sys.exit(0 if mode == "ok" else 1)
"""


@pytest.fixture
def fake_readpst(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    script = tmp_path / "tools" / "readpst.py"
    script.parent.mkdir()
    script.write_text(FAKE_READPST, encoding="utf-8")
    inbox = tmp_path / "tools" / "inbox.mbox"
    inbox.write_bytes(mbox(message()))

    def use(mode: str) -> None:
        monkeypatch.setattr(
            email_mod,
            "readpst_command",
            lambda path, out: [sys.executable, str(script), str(out), mode, str(inbox)],
        )

    return use


def test_a_pst_becomes_its_folders_mailboxes_and_contacts(tmp_path: Path, fake_readpst: Any) -> None:
    fake_readpst("ok")
    expansion, out = run_expand(tmp_path, b"!BDN" + bytes(600), "pst")
    found = contents(out, expansion)
    assert list(found) == ["Contacts/contacts", "Inbox/mbox"]
    assert sniff(BytesSource(found["Inbox/mbox"])).format == "mbox"
    assert sniff(BytesSource(found["Contacts/contacts"])).format == "vcard"
    assert not list(tmp_path.glob("pst-*"))  # readpst's output is gone


def test_a_pst_readpst_partly_read_keeps_what_it_wrote(tmp_path: Path, fake_readpst: Any) -> None:
    fake_readpst("partial")
    expansion, _ = run_expand(tmp_path, b"!BDN" + bytes(600), "pst")
    assert expansion.entries == 2


def test_a_pst_readpst_cannot_read_is_corrupt(tmp_path: Path, fake_readpst: Any) -> None:
    fake_readpst("fail")
    with pytest.raises(ParseError) as caught:
        run_expand(tmp_path, b"!BDN" + bytes(600), "pst")
    assert caught.value.reason == CORRUPT_FILE
    assert caught.value.detail == "the Outlook data file cannot be read (readpst 1)"


def test_a_pst_that_takes_too_long_is_corrupt(
    tmp_path: Path, fake_readpst: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_readpst("slow")
    monkeypatch.setattr(email_mod, "READPST_TIMEOUT_S", 1)
    with pytest.raises(ParseError) as caught:
        run_expand(tmp_path, b"!BDN" + bytes(600), "pst")
    assert (caught.value.reason, caught.value.detail) == (
        CORRUPT_FILE,
        "the Outlook data file took too long to read",
    )


def test_without_readpst_a_pst_is_unsupported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(email_mod.shutil, "which", lambda name: None)
    with pytest.raises(ParseError) as caught:
        run_expand(tmp_path, b"!BDN" + bytes(600), "pst")
    assert caught.value.reason == UNSUPPORTED_FORMAT


def test_readpst_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(email_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert readpst_command(Path("in.pst"), Path("out")) == [
        "/usr/bin/readpst",
        "-q",
        "-r",
        "-b",
        "-8",
        "-cv",
        "-o",
        "out",
        "in.pst",
    ]


# ------------------------------------------------------------------------------------------------- routing
@pytest.mark.parametrize(
    ("data", "fmt"),
    [
        (message().as_bytes(), "eml"),
        (mbox(message()), "mbox"),
        (outlook(), "msg"),
        (b"!BDN" + bytes(600), "pst"),
    ],
)
def test_email_files_are_containers(data: bytes, fmt: str) -> None:
    sniffed = sniff(BytesSource(data))
    assert sniffed.format == fmt
    assert route_decision(sniffed, default_registry()).parser == ARCHIVE


def test_the_messages_parser_is_registered_for_the_sandbox() -> None:
    parser = default_registry().get("email")
    assert parser.formats == frozenset({"eml", "msg", "mbox"})
    assert parser.detect(SniffResult("pst", MIME["pst"], "pst", None)) == 0.0
