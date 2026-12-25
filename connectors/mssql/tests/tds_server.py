"""A stand-in SQL Server: as much of its protocol (MS-TDS 7.4) as a sign-in, a statement and its answer take, with what
a hostile or broken one would say in their place. Microsoft has no server for this processor; the real one runs in CI's
x86 job (``mssql_server.py``)."""

from __future__ import annotations

import contextlib
import select
import socket
import ssl
import struct
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

SQL_BATCH, RPC, RESPONSE, ATTENTION, TRANSACTION, LOGIN7, PRELOGIN = 1, 3, 4, 6, 14, 16, 18
OFF, ON, NOT_SUPPORTED, REQUIRED = 0, 1, 2, 3
PACKET = 4096


class GoneError(Exception):
    """The client closed the connection."""


@dataclass(frozen=True)
class Sent:
    """How a type's values are sent: what its column says of itself, a value's bytes, and how their number is written:
    in one byte, in two, or as a value that may be longer comes, in pieces."""

    says: bytes
    raw: Callable[[Any], bytes]
    number: str = "B"

    def value(self, value: Any) -> bytes:
        if value is None:
            return {"B": b"\0", "H": b"\xff\xff", "Q": b"\xff" * 8}[self.number]
        raw = self.raw(value)
        if self.number == "Q":
            return struct.pack("<QI", len(raw), len(raw)) + raw + (struct.pack("<I", 0) if raw else b"")
        return struct.pack(f"<{self.number}", len(raw)) + raw


@dataclass(frozen=True)
class Rows:
    """An answer: whole numbers, texts and bytes, and whatever else a column says it is."""

    columns: Sequence[tuple[str, type | Sent]]
    rows: Sequence[Sequence[Any]]


@dataclass(frozen=True)
class Refused:
    number: int
    severity: int = 16
    words: str = "words the server chose"


@dataclass
class Asked:
    """What clients said, in order."""

    logins: list[dict[str, str]] = field(default_factory=list)
    statements: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)
    attentions: int = 0
    transactions: list[str] = field(default_factory=list)
    connections: int = 0
    left: int = 0  # how many of those are over


# ---------------------------------------------------------------------------------------------------- tokens


def b_varchar(text: str) -> bytes:
    return bytes([len(text)]) + text.encode("utf-16le")


def us_varchar(text: str) -> bytes:
    return struct.pack("<H", len(text)) + text.encode("utf-16le")


def token(kind: int, body: bytes) -> bytes:
    return bytes([kind]) + struct.pack("<H", len(body)) + body


def env_change(kind: int, body: bytes) -> bytes:
    return token(0xE3, bytes([kind]) + body)


def routing(host: str, port: int, kind: int = 20) -> bytes:
    value = struct.pack("<BH", 0, port) + us_varchar(host) + (us_varchar("shop") if kind == 21 else b"")
    return env_change(kind, struct.pack("<H", len(value)) + value + b"\0\0")


def partner(host: str) -> bytes:
    return env_change(13, b_varchar(host) + b"\0")


def done(kind: int = 0xFD, status: int = 0, count: int = 0) -> bytes:
    return bytes([kind]) + struct.pack("<HHQ", status, 0, count)


def refusal(why: Refused) -> bytes:
    body = struct.pack("<iBB", why.number, 1, why.severity) + us_varchar(why.words) + b_varchar("stand-in")
    return token(0xAA, body + b_varchar("") + struct.pack("<i", 1)) + done(status=2)


WELCOME = (
    env_change(1, b_varchar("shop") + b_varchar("master"))
    + env_change(7, b"\x05\x09\x04\xd0\x00\x34\0")
    + env_change(2, b_varchar("us_english") + b_varchar(""))
    + token(0xAD, b"\x01\x74\x00\x00\x04" + b_varchar("Microsoft SQL Server") + b"\x10\x00\x03\xe8")
    + env_change(4, b_varchar("4096") + b_varchar("4096"))
)
WELCOMED = WELCOME + done()

MANY, LONG, LATIN = struct.pack("<H", 8000), b"\xff\xff", b"\x09\x04\xd0\x00\x34"


def _wide(value: Any) -> bytes:
    return str(value).encode("utf-16le")


def _money(value: Decimal) -> bytes:
    return struct.pack("<iI", *divmod(int(value.scaleb(4)), 2**32))


def exact(scale: int) -> Sent:
    """A decimal of 38 digits."""

    def raw(value: Decimal) -> bytes:
        return bytes([value >= 0]) + int(abs(value).scaleb(scale)).to_bytes(16, "little")

    return Sent(bytes([0x6A, 17, 38, scale]), raw)


BIT = Sent(b"\x68\x01", lambda value: bytes([value]))
TINY = Sent(b"\x26\x01", lambda value: bytes([value]))
FLOAT = Sent(b"\x6d\x08", lambda value: struct.pack("<d", value))
REAL = Sent(b"\x6d\x04", lambda value: struct.pack("<f", value))
MONEY = Sent(b"\x6e\x08", _money)
DAY = Sent(b"\x28", lambda value: struct.pack("<I", value.toordinal() - 1)[:3])
GUID = Sent(b"\x24\x10", lambda value: value.bytes_le)
CODE_PAGE = Sent(b"\xa7" + MANY + LATIN, lambda value: value.encode("cp1252"), "H")
LONG_TEXT = Sent(b"\xe7" + LONG + LATIN, _wide, "Q")
LONG_BYTES = Sent(b"\xa5" + LONG, bytes, "Q")
SENT: dict[type, Sent] = {
    int: Sent(b"\x26\x08", lambda value: struct.pack("<q", value)),
    bytes: Sent(b"\xa5" + MANY, bytes, "H"),
    str: Sent(b"\xe7" + MANY + LATIN, _wide, "H"),
}


def answer(rows: Rows) -> bytes:
    said, kinds = bytes([0x81]) + struct.pack("<H", len(rows.columns)), list[Sent]()
    for name, kind in rows.columns:
        kinds.append(kind if isinstance(kind, Sent) else SENT.get(kind, SENT[str]))
        said += struct.pack("<IH", 0, 9) + kinds[-1].says + b_varchar(name)
    for row in rows.rows:
        said += b"\xd1" + b"".join(kind.value(value) for value, kind in zip(row, kinds, strict=True))
    return said


# ---------------------------------------------------------------------------------------------------- the line


def packets(kind: int, body: bytes) -> bytes:
    said, parts = b"", [body[i : i + PACKET - 8] for i in range(0, len(body), PACKET - 8)] or [b""]
    for n, part in enumerate(parts, 1):
        said += struct.pack(">BBHHBB", kind, n == len(parts), len(part) + 8, 51, n % 256, 0) + part
    return said


class Line:
    """One client's connection: packets as they are, or inside TLS once there is one."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.tls: ssl.SSLObject | None = None
        self.incoming, self.outgoing, self.held = ssl.MemoryBIO(), ssl.MemoryBIO(), b""

    def _more(self) -> bytes:
        while True:
            if self.tls is not None:
                try:
                    if found := self.tls.read(65536):
                        return found
                except ssl.SSLWantReadError:
                    pass
            data = self.sock.recv(65536)
            if not data:
                raise GoneError
            if self.tls is None:
                return data
            self.incoming.write(data)

    def packet(self) -> tuple[int, bool, bytes]:
        while len(self.held) < 8 or len(self.held) < struct.unpack(">H", self.held[2:4])[0]:
            said = self._more()
            if self.tls is not None and (self.held or len(said) != int.from_bytes(said[2:4], "big")):
                raise GoneError  # one packet a record of TLS: the real one hangs up as well
            self.held += said
        kind, last, size = struct.unpack(">BBH", self.held[:4])
        body, self.held = self.held[8:size], self.held[size:]
        return kind, bool(last & 1), body

    def message(self) -> tuple[int, bytes]:
        body, last, kind = b"", False, 0
        while not last:
            kind, last, part = self.packet()
            body += part
        return kind, body

    def send(self, kind: int, body: bytes) -> None:
        self.raw(packets(kind, body))

    def raw(self, data: bytes) -> None:
        if self.tls is not None:
            self.tls.write(data)
            data = self.outgoing.read()
        self.sock.sendall(data)

    def secure(self, context: ssl.SSLContext) -> None:
        tls = context.wrap_bio(self.incoming, self.outgoing, server_side=True)
        while True:
            try:
                tls.do_handshake()
                finished = True
            except ssl.SSLWantReadError:
                finished = False
            if said := self.outgoing.read():
                self.sock.sendall(packets(PRELOGIN, said))
            if finished:
                break
            self.incoming.write(self.message()[1])
        self.tls = tls


def options(body: bytes) -> dict[int, bytes]:
    found, at = {}, 0
    while body[at] != 0xFF:
        kind, offset, size = struct.unpack(">BHH", body[at : at + 5])
        found[kind], at = body[offset : offset + size], at + 5
    return found


VERSION_16 = b"\x10\x00\x03\xe8\0\0"  # SQL Server 2022


def prelogin(encryption: int, version: bytes = VERSION_16) -> bytes:
    values = {0: version, 1: bytes([encryption]), 2: b"\0", 3: b"", 4: b"\0"}
    head, body, at = b"", b"", len(values) * 5 + 1
    for kind, value in values.items():
        head += struct.pack(">BHH", kind, at + len(body), len(value))
        body += value
    return head + b"\xff" + body


def login(body: bytes) -> dict[str, str]:
    names = ("machine", "user", "password", "app", "server", "_extension", "library", "language", "database")
    found = {}
    for n, name in enumerate(names):
        at, size = struct.unpack("<HH", body[36 + 4 * n : 40 + 4 * n])
        raw = body[at : at + 2 * size]
        if name == "password":  # written backwards, half a byte at a time, and turned over
            raw = bytes(((b ^ 0xA5) >> 4) | (((b ^ 0xA5) & 0x0F) << 4) for b in raw)
        found[name] = raw.decode("utf-16le", "replace")
    return found


def _value(body: bytes, at: int) -> tuple[Any, int]:
    """A parameter's value, from its type on, and where the next one begins: the types this driver binds DCS's as."""
    kind = body[at]
    if kind in (
        0x26,
        0x68,
        0x6D,
        0x6A,
        0x6C,
        0x28,
        0x2A,
    ):  # whole numbers, bits, floats, decimals, dates, date-times
        at += 1 + {0x6A: 3, 0x6C: 3, 0x28: 0}.get(kind, 1)
        scale, size = body[at - 1], body[at]
        raw, at = body[at + 1 : at + 1 + size], at + 1 + size
        if not raw:
            return None, at
        if kind == 0x6D:
            return struct.unpack("<d" if size == 8 else "<f", raw)[0], at
        if kind in (0x6A, 0x6C):
            number = Decimal(int.from_bytes(raw[1:], "little")).scaleb(-scale)
            return number if raw[0] else -number, at
        if kind == 0x28:
            return date.fromordinal(1 + int.from_bytes(raw, "little")), at
        return raw if kind == 0x2A else int.from_bytes(raw, "little", signed=size > 1), at
    if kind in (0xE7, 0xA5, 0xA7):  # text, bytes, text of one code page
        most, at = struct.unpack("<H", body[at + 1 : at + 3])[0], at + (3 if kind == 0xA5 else 8)
        if most == 0xFFFF:  # in pieces
            whole, at, raw = struct.unpack("<Q", body[at : at + 8])[0], at + 8, b""
            while whole != 2**64 - 1 and (size := struct.unpack("<I", body[at : at + 4])[0]):
                raw, at = raw + body[at + 4 : at + 4 + size], at + 4 + size
            at += 0 if whole == 2**64 - 1 else 4
            missing = whole == 2**64 - 1
        else:
            size = struct.unpack("<H", body[at : at + 2])[0]
            missing = size == 0xFFFF
            raw, at = (b"", at + 2) if missing else (body[at + 2 : at + 2 + size], at + 2 + size)
        if missing:
            return None, at
        return raw.decode("utf-16le") if kind == 0xE7 else bytes(raw), at
    raise AssertionError(f"a parameter of a type nobody here knows: {kind:#x}")


def called(body: bytes) -> tuple[str, tuple[Any, ...]]:
    """What a procedure's call asks for: ``sp_prepexec``'s statement and its values, or another's parameters."""
    size = struct.unpack("<H", body[:2])[0]
    number = struct.unpack("<H", body[2:4])[0] if size == 0xFFFF else 0
    name = "" if size == 0xFFFF else body[2 : 2 + 2 * size].decode("utf-16le")
    at, values = (4 if size == 0xFFFF else 2 + 2 * size) + 2, list[Any]()
    while at < len(body):
        at += 2 + 2 * body[at]  # its name and whether it is one to give back
        value, at = _value(body, at)
        values.append(value)
    if number == 13:  # a handle to give back, the parameters' types, the statement, and their values
        return values[2], tuple(values[3:])
    if number == 10:  # sp_executesql: the statement first
        return values[0], tuple(values[2:])
    return name or f"procedure {number}", tuple(values)


def statement(kind: int, body: bytes) -> tuple[str, tuple[Any, ...]]:
    """What a client asks for, and with which values."""
    body = body[struct.unpack("<I", body[:4])[0] :]
    return (body.decode("utf-16le"), ()) if kind == SQL_BATCH else called(body)


def transaction(body: bytes) -> tuple[str, bytes]:
    """What a client asks of its transaction, and the answer: a number for one that begins, none for one that ends."""
    (what,) = struct.unpack("<H", body[struct.unpack("<I", body[:4])[0] :][:2])
    number = b"\x08" + struct.pack("<Q", 7)
    said = {
        5: ("begin", 8, number + b"\0"),
        7: ("commit", 9, b"\0" + number),
        8: ("rollback", 10, b"\0" + number),
    }
    name, kind, change = said[what]
    return name, env_change(kind, change) + done()


Reply = Rows | Refused | bytes | None


@contextmanager
def serving(
    reply: Callable[..., Reply] = lambda *_: None,
    *,
    context: ssl.SSLContext | None = None,
    encryption: int | None = None,
    welcome: bytes | Callable[[int], bytes] = WELCOMED,
    greet: Callable[[socket.socket], bool] = lambda _: True,
    slow_s: float = 0,
    version: bytes = VERSION_16,
    mute: str = "",
) -> Iterator[tuple[int, Asked]]:
    """A server on this machine: its port, and what it was asked. ``reply`` answers a ``SELECT``, and nothing is
    what a session's settings and the driver's own questions get; bytes are sent as they are, whatever they are.
    ``welcome``: what follows a sign-in, or what makes it of this server's port. ``greet``: what happens first, and
    whether the protocol follows. ``slow_s``: how long a ``SELECT`` takes, unless it is told to stop. ``mute``: what it
    never answers."""
    asked, listener = Asked(), socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    says = (ON if context else NOT_SUPPORTED) if encryption is None else encryption

    def talk(sock: socket.socket) -> None:
        line = Line(sock)
        line.message()
        line.send(RESPONSE, prelogin(says, version))
        if context is not None:
            line.secure(context)
        _, body = line.message()
        asked.logins.append(login(body))
        line.send(RESPONSE, welcome if isinstance(welcome, bytes) else welcome(port))
        while True:
            kind, body = line.message()
            if kind == ATTENTION:
                asked.attentions += 1
                line.send(RESPONSE, done(status=0x20))
                continue
            if kind == TRANSACTION:
                name, said = transaction(body)
                asked.transactions.append(name)
                if name != mute:
                    line.send(RESPONSE, said)
                continue
            text, values = statement(kind, body)
            asked.statements.append((text, values))
            if mute and mute in text:
                continue
            if slow_s and "SELECT" in text and select.select([sock], [], [], slow_s)[0]:
                continue  # it is told to stop, next
            found = reply(text, *values) if "SELECT" in text else None
            if isinstance(found, bytes):
                line.raw(found)
                continue
            if isinstance(found, Refused):
                line.send(RESPONSE, refusal(found))
                continue
            rows = b"" if found is None else answer(found)
            count = 0 if found is None else len(found.rows)
            line.send(
                RESPONSE,
                rows
                + (done(0xFF, 0x11, count) + b"\x79\0\0\0\0" if kind == RPC else b"")
                + (done(0xFE) if kind == RPC else done(status=0x10, count=count)),
            )

    def one(sock: socket.socket) -> None:
        with sock, contextlib.suppress(OSError, GoneError, struct.error, IndexError):
            sock.settimeout(30)
            if greet(sock):
                talk(sock)
        asked.left += 1

    def serve() -> None:
        while True:
            try:
                sock, _ = listener.accept()
            except OSError:  # closed: the test is over
                return
            asked.connections += 1
            threading.Thread(target=one, args=(sock,), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    try:
        yield port, asked
    finally:
        with contextlib.suppress(OSError):
            listener.shutdown(socket.SHUT_RDWR)
        listener.close()
