"""The way Microsoft's ODBC driver takes to an owner's server (ADR-0186 §2).

The driver connects by itself. It cannot be handed a socket, nor told which CA one connection trusts, and it goes where
a server sends it: to another address (``ROUTING``), to a mirror's (``DATABASE_MIRRORING_PARTNER``), addresses nobody
checked. So it is sent to this machine instead, to a ``Gate`` that takes one connection and no second, and it is the
gate that goes to the server: to the address the acquire worker's guard checked, with TLS by the owner's rules
(``tls_context``) before a word of the sign-in passes. The driver is told the server has no TLS; what it says then
travels inside the gate's.

Of the protocol (MS-TDS 7.4) the gate reads the greeting, which TLS begins in, and the answer to the sign-in, where a
server may name another address. After that it passes bytes on, and minds only that an answer comes to an end. The
driver ends what takes too long by itself, but not before DCS could tell it how long that is: what it asks as it
connects, a server that falls silent would keep it waiting for without end.
"""

from __future__ import annotations

import contextlib
import selectors
import socket
import ssl
import struct
import threading
import time
from collections.abc import Callable, Iterator
from typing import Final

from dcs_connector_sdk.sql.base import Target, Tls
from dcs_connector_sdk.sql.tls import tls_context

HEADER: Final = struct.Struct(
    ">BBHHBB"
)  # type, status, length with these eight bytes, process, number, window
PACKET: Final = 4_096  # before a server agrees to more
LAST: Final = 0x01  # a status: the message ends here
LOGIN: Final = 16
ANSWER: Final = 4
GREETING: Final = 18
MOST: Final = 65_536  # bytes of a greeting, of a sign-in and of its answer
READ: Final = 65_536

VERSION, ENCRYPTION, INSTANCE, THREAD, MARS, END = 0, 1, 2, 3, 4, 0xFF  # what a greeting says
ON, NOT_SUPPORTED, REQUIRED = 1, 2, 3  # of encryption

CHANGE: Final = 0xE3
PARTNER: Final = 13
ROUTES: Final = (20, 21)
SHORT: Final = frozenset({CHANGE, 0xAA, 0xAB, 0xAD, 0xED})  # tokens with their length in two bytes
LONG: Final = frozenset({0xE4, 0xEE})  # in four
FIXED: Final = {0xFD: 12, 0xFE: 12, 0xFF: 12, 0x79: 4}
FEATURES: Final = 0xAE


class RedirectedError(OSError):
    """The server sent DCS on to another address."""


class SilentError(OSError):
    """The server did not finish an answer it had begun, or never began one."""


class ProtocolError(OSError):
    """What the other side said is not what the protocol has."""


# ---------------------------------------------------------------------------------------------- the protocol


def packets(kind: int, body: bytes) -> bytes:
    """A message, cut into packets."""
    room = PACKET - HEADER.size
    parts = [body[at : at + room] for at in range(0, len(body), room)] or [b""]
    return b"".join(
        HEADER.pack(kind, LAST if n == len(parts) else 0, HEADER.size + len(part), 0, n % 256, 0) + part
        for n, part in enumerate(parts, start=1)
    )


def message(more: Callable[[], bytes], held: bytearray) -> tuple[int, bytes, bytes]:
    """The next message: its type, what it says, and the packets it came in. ``held`` keeps what was read past it."""
    said, raw = bytearray(), bytearray()
    while True:
        while len(held) < HEADER.size or len(held) < _size(held):
            data = more()
            if not data:
                raise ConnectionResetError
            held += data
        kind, status, size = held[0], held[1], _size(held)
        said += held[HEADER.size : size]
        raw += held[:size]
        del held[:size]
        if len(raw) > MOST:
            raise ProtocolError
        if status & LAST:
            return kind, bytes(said), bytes(raw)


def whole(held: bytearray) -> Iterator[bytes]:
    """The packets ``held`` has in full, taken out of it. A server reads a record of TLS as one packet, and hangs up on
    two in one or one in two; so each goes to it by itself, however the driver's came."""
    while len(held) >= HEADER.size and len(held) >= (size := _size(held)):
        packet = bytes(held[:size])
        del held[:size]
        yield packet


def _size(packet: bytearray) -> int:
    size = int.from_bytes(packet[2:4], "big")
    if size < HEADER.size:
        raise ProtocolError
    return size


def greeting(encryption: int, version: bytes = bytes(6)) -> bytes:
    """``PRELOGIN``: a version, how to encrypt, no named instance, no thread, one statement at a time."""
    says = {VERSION: version, ENCRYPTION: bytes([encryption]), INSTANCE: b"\0", THREAD: bytes(4), MARS: b"\0"}
    head, body, at = b"", b"", 5 * len(says) + 1
    for option, value in says.items():
        head += struct.pack(">BHH", option, at + len(body), len(value))
        body += value
    return head + bytes([END]) + body


def greeted(said: bytes) -> tuple[bytes, int]:
    """What a server's greeting says: its version, and how it encrypts."""
    options: dict[int, bytes] = {}
    for at in range(0, len(said), 5):
        if said[at] == END or at + 5 > len(said):
            break
        option, start, size = struct.unpack_from(">BHH", said, at)
        options[option] = said[start : start + size]
    version, encryption = options.get(VERSION, b""), options.get(ENCRYPTION, b"")
    if len(version) != 6 or len(encryption) != 1:
        raise ProtocolError
    return version, encryption[0]


def admitted(answer: bytes) -> bytes:
    """A server's answer to a sign-in without the name of its mirror, which the driver would turn to when this server
    is gone. ``RedirectedError`` when it names another address to go to now."""
    kept, at = bytearray(), 0
    while at < len(answer):
        end = _end(answer, at)
        change = answer[at + 3] if answer[at] == CHANGE and end > at + 3 else None
        if change in ROUTES:
            raise RedirectedError
        if change != PARTNER:
            kept += answer[at:end]
        at = end
    return bytes(kept)


def _end(answer: bytes, at: int) -> int:
    """Where the token at ``at`` ends. A token no sign-in is answered with is none DCS passes on unread."""
    kind, body = answer[at], at + 1
    if kind in SHORT:
        end = body + 2 + int.from_bytes(answer[body : body + 2], "little")
    elif kind in LONG:
        end = body + 4 + int.from_bytes(answer[body : body + 4], "little")
    elif kind in FIXED:
        end = body + FIXED[kind]
    elif kind == FEATURES:
        end = body
        while end < len(answer) and answer[end] != 0xFF:  # a feature's number, its length, what it says
            end += 5 + int.from_bytes(answer[end + 1 : end + 5], "little")
        end += 1
    else:
        raise ProtocolError
    if end > len(answer):
        raise ProtocolError
    return end


class Answers:
    """Follows a server's packets as they pass, however they are cut: whether the last one ended its message."""

    def __init__(self) -> None:
        self.over = True
        self._head, self._left, self._last = bytearray(), 0, False

    def feed(self, data: bytes) -> None:
        at = 0
        while at < len(data):
            if self._left == 0:
                missing = HEADER.size - len(self._head)
                self._head += data[at : at + missing]
                at += missing
                self.over = False
                if len(self._head) < HEADER.size:
                    return
                self._left = _size(self._head) - HEADER.size
                self._last = bool(self._head[1] & LAST)
                self._head.clear()
            else:
                step = min(self._left, len(data) - at)
                self._left -= step
                at += step
            if self._left == 0:
                self.over = self._last


# ---------------------------------------------------------------------------------------------------- the server


def trusted(tls: Tls) -> ssl.SSLContext:
    """What a server's certificate is checked by. Inside an SSH tunnel (``none``) the tunnel protects what passes, and
    this end of it has no name to check: TLS is made all the same where the server has it, since many a server lets
    nobody in without, and as an old one can."""
    if tls.mode == "none":
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
        context.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED
        context.set_ciphers("DEFAULT:@SECLEVEL=0")
    else:
        context = tls_context(tls)
    context.maximum_version = ssl.TLSVersion.TLSv1_2  # the last one that TDS 7 carries in its greeting
    return context


class Server:
    """DCS's connection to an owner's server, greeted, and inside TLS where it has any."""

    def __init__(self, target: Target, context: ssl.SSLContext, patience_s: float, *, plain: bool) -> None:
        self.sock = socket.create_connection((target.address, target.port), patience_s)
        self._tls: ssl.SSLObject | None = None
        self._in, self._out, self._held = ssl.MemoryBIO(), ssl.MemoryBIO(), bytearray()
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.sock.sendall(packets(GREETING, greeting(ON)))
            kind, said, _ = message(self._raw, self._held)
            if kind != ANSWER:
                raise ProtocolError
            self.version, offered = greeted(said)
            if offered in (ON, REQUIRED):
                self._secure(context, target.host)
            elif offered != NOT_SUPPORTED:
                raise ProtocolError
            elif not plain:
                raise ssl.SSLError("the server has no TLS")
        except BaseException:
            self.sock.close()
            raise

    def _raw(self) -> bytes:
        return self.sock.recv(READ)

    def _secure(self, context: ssl.SSLContext, host: str) -> None:
        """TLS's handshake, which TDS 7 carries in packets of the greeting's kind; what follows is TLS's alone."""
        tls = context.wrap_bio(self._in, self._out, server_hostname=host)
        while True:
            try:
                tls.do_handshake()
                made = True
            except ssl.SSLWantReadError:
                made = False
            if said := self._out.read():
                self.sock.sendall(packets(GREETING, said))
            if made:
                break
            self._in.write(message(self._raw, self._held)[1])
        self._tls = tls

    @property
    def certificate(self) -> bytes | None:
        return None if self._tls is None else self._tls.getpeercert(binary_form=True)

    def send(self, data: bytes) -> None:
        if self._tls is not None:
            self._tls.write(data)
            data = self._out.read()
        self.sock.sendall(data)

    def read(self) -> bytes | None:
        """What has come; nothing when it is not yet a whole record of TLS; None when the server is gone."""
        data = self._raw()
        if not data:
            return None
        if self._tls is None:
            return data
        self._in.write(data)
        found = bytearray()
        with contextlib.suppress(ssl.SSLWantReadError):
            while said := self._tls.read(READ):
                found += said
            return bytes(found) or None  # TLS was ended
        return bytes(found)

    def answer(self) -> bytes:
        """The answer to a sign-in."""

        def more() -> bytes:
            while (data := self.read()) == b"":
                pass
            return data or b""

        kind, said, _ = message(more, bytearray())
        if kind != ANSWER:
            raise ProtocolError
        return said


# ------------------------------------------------------------------------------------------------------ the gate


class Gate:
    """One connection of the driver's to one server. ``port``: where on this machine the driver finds it. ``fault``:
    why it ended, when it was not the driver that left."""

    def __init__(self, target: Target, *, patience_s: float, silence_s: float) -> None:
        self.fault: Exception | None = None
        self._patience_s, self._silence_s = patience_s, silence_s
        self._server = Server(target, trusted(target.tls), patience_s, plain=target.tls.mode == "none")
        self._driver: socket.socket | None = None
        self._said = bytearray()  # by the driver, and not yet a whole packet
        self._listener = socket.create_server(("127.0.0.1", 0), backlog=1)
        self._listener.settimeout(patience_s)
        self.port: int = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._run, name="dcs-mssql-gate", daemon=True)
        self._thread.start()

    def close(self) -> None:
        """Ends both connections, whatever is on its way: each wait of the gate's ends with them."""
        for sock in (self._driver, self._server.sock, self._listener):
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
        self._thread.join(self._patience_s)

    def _run(self) -> None:
        try:
            with self._listener:
                self._driver, _ = self._listener.accept()
            self._driver.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._admit(self._driver)
            self._driver.settimeout(None)  # it reads when DCS asks it for rows, and leaves when DCS does
            self._relay(self._driver)
        except Exception as exc:  # noqa: BLE001 - said by whoever uses the driver, which sees a connection end
            self.fault = exc
        finally:  # the driver learns of it last, when ``fault`` says why
            self._server.sock.close()
            if self._driver is not None:
                self._driver.close()

    def _admit(self, driver: socket.socket) -> None:
        driver.settimeout(self._patience_s)
        kind, _, _ = message(lambda: driver.recv(READ), self._said)
        if kind != GREETING:
            raise ProtocolError
        # The server's own version: the driver speaks to each as it needs, and to none before SQL Server 2005
        driver.sendall(packets(ANSWER, greeting(NOT_SUPPORTED, self._server.version)))
        kind, _, raw = message(lambda: driver.recv(READ), self._said)
        if kind != LOGIN:
            raise ProtocolError
        for packet in whole(bytearray(raw)):
            self._server.send(packet)
        driver.sendall(packets(ANSWER, admitted(self._server.answer())))

    def _relay(self, driver: socket.socket) -> None:
        answers, server = Answers(), self._server
        with selectors.DefaultSelector() as waiting:
            waiting.register(driver, selectors.EVENT_READ)
            waiting.register(server.sock, selectors.EVENT_READ)
            heard = time.monotonic()
            while True:
                left = None if answers.over else heard + self._silence_s - time.monotonic()
                ready = [key.fileobj for key, _ in waiting.select(None if left is None else max(left, 0))]
                if not ready:
                    raise SilentError
                if driver in ready:
                    try:
                        said = driver.recv(READ)
                    except ConnectionError:
                        return
                    if not said:
                        return
                    self._said += said
                    for packet in whole(self._said):
                        server.send(packet)
                    if answers.over:
                        answers.over, heard = False, time.monotonic()
                if server.sock in ready:
                    data = server.read()
                    if data is None:
                        raise ConnectionResetError
                    answers.feed(data)
                    heard = time.monotonic()
                    with contextlib.suppress(ConnectionError):  # the driver left: it says so itself, next
                        driver.sendall(data)


def certificate(target: Target, patience_s: float) -> bytes | None:
    """The certificate a server shows, looked at and not trusted; None when it has no TLS. No sign-in follows."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    server = Server(target, context, patience_s, plain=True)
    with server.sock:
        return server.certificate


__all__ = [
    "Answers",
    "Gate",
    "ProtocolError",
    "RedirectedError",
    "SilentError",
    "admitted",
    "certificate",
    "greeted",
    "greeting",
    "message",
    "packets",
    "trusted",
    "whole",
]
