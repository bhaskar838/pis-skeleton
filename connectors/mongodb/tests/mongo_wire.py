"""MongoDB's wire protocol as far as PyMongo signs in and reads: who the server is, SCRAM-SHA-256, and what each command
is answered, given in Python. With it the connector's own connections are tested without a server: which commands it
sends, to whom, and what it makes of an answer. ``test_mongodb_db.py`` asks a real one."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import secrets
import socket
import struct
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any

import bson

from control_api.certificates_testing import Issued

OP_REPLY, OP_QUERY, OP_MSG = 1, 2004, 2013
HEADER = struct.Struct("<iiii")
QUIET = ("hello", "ismaster", "saslstart", "saslcontinue", "endsessions", "killcursors")

Answer = Callable[[Mapping[str, Any]], Mapping[str, Any]]


def refusal(code: int) -> dict[str, Any]:
    return {
        "ok": 0.0,
        "code": code,
        "codeName": "Whatever",
        "errmsg": "a message that may hold a value: 4111",
    }


def batch(docs: Sequence[Mapping[str, Any]], more: int = 0) -> dict[str, Any]:
    return {"ok": 1.0, "cursor": {"id": bson.Int64(more), "ns": "shop.any", "firstBatch": list(docs)}}


class Wire:
    """One server on this machine. ``asked`` holds every command that was no part of signing in."""

    def __init__(
        self, answers: Mapping[str, Answer], password: str, *, issued: Issued | None = None, version: int = 25
    ) -> None:
        self.answers, self.password, self.version = answers, password, version
        self.asked: list[dict[str, Any]] = []
        self.signed_in = 0
        self.refuse: int | None = None  # the error a sign-in gets
        self.silent = False  # takes a connection and says nothing
        self.context = None if issued is None else issued.server_context()
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self.listener.getsockname()[1]
        self.closing = threading.Event()

    # -- the server ------------------------------------------------------------------------------------------------

    def serve(self) -> None:
        while not self.closing.is_set():
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self.talk, args=(conn,), daemon=True).start()

    def talk(self, conn: socket.socket) -> None:
        conn.settimeout(20)
        try:
            if self.silent:
                self.closing.wait(20)
                return
            if self.context is not None:
                conn = self.context.wrap_socket(conn, server_side=True)
            told: dict[str, Any] = {}
            while True:
                self.one(conn, told)
        except (OSError, EOFError, ValueError, struct.error):
            pass
        finally:
            conn.close()

    @staticmethod
    def exactly(conn: socket.socket, size: int) -> bytes:
        out = b""
        while len(out) < size:
            if not (more := conn.recv(size - len(out))):
                raise EOFError
            out += more
        return out

    def one(self, conn: socket.socket, told: dict[str, Any]) -> None:
        length, request, _, opcode = HEADER.unpack(self.exactly(conn, HEADER.size))
        if not HEADER.size < length < 1_000_000:
            raise ValueError("no MongoDB message")  # a TLS hello, to a server that has none
        body = self.exactly(conn, length - HEADER.size)
        if opcode == OP_QUERY:  # the first words of a driver that knows nothing of the server yet
            start = body.index(b"\0", 4) + 1 + 8
            doc = bson.encode(self.answer(bson.decode(body[start:]), told))
            reply = struct.pack("<iqii", 8, 0, 0, 1) + doc
            opcode = OP_REPLY
        else:
            assert opcode == OP_MSG and body[4] == 0
            reply = struct.pack("<Ib", 0, 0) + bson.encode(self.answer(bson.decode(body[5:]), told))
        conn.sendall(HEADER.pack(HEADER.size + len(reply), 1, request, opcode) + reply)

    def answer(self, command: Mapping[str, Any], told: dict[str, Any]) -> Mapping[str, Any]:
        name = next(iter(command))
        if name.lower() in ("hello", "ismaster"):
            return {
                "ok": 1.0, "helloOk": True, "ismaster": True, "isWritablePrimary": True, "minWireVersion": 0,
                "maxWireVersion": self.version, "maxBsonObjectSize": 16_777_216, "maxWriteBatchSize": 100_000,
                "maxMessageSizeBytes": 48_000_000, "saslSupportedMechs": ["SCRAM-SHA-256"],
            }  # fmt: skip
        if name in ("saslStart", "saslContinue"):
            return refusal(self.refuse) if self.refuse else self.scram(command, told)
        if name.lower() not in QUIET:
            self.asked.append(dict(command))
        return self.answers[name](command) if name in self.answers else {"ok": 1.0}

    def scram(self, command: Mapping[str, Any], told: dict[str, Any]) -> Mapping[str, Any]:
        """RFC 7677, the server's side; who signs in is checked as MongoDB does."""
        said = bytes(command["payload"]).decode()
        if "saslStart" in command:
            told["first"] = said.removeprefix("n,,")
            nonce = told["first"].split("r=", 1)[1] + secrets.token_hex(8)
            told["salt"] = secrets.token_bytes(16)
            told["reply"] = f"r={nonce},s={base64.b64encode(told['salt']).decode()},i=4096"
            return {"ok": 1.0, "conversationId": 1, "done": False, "payload": told["reply"].encode()}
        without, _, proof = said.rpartition(",p=")
        key = hashlib.pbkdf2_hmac("sha256", self.password.encode(), told["salt"], 4096)
        words = ",".join((told["first"], told["reply"], without)).encode()
        client = hmac.digest(key, b"Client Key", "sha256")
        signature = hmac.digest(hashlib.sha256(client).digest(), words, "sha256")
        if bytes(a ^ b for a, b in zip(client, signature, strict=True)) != base64.b64decode(proof):
            return refusal(18)
        self.signed_in += 1
        final = hmac.digest(hmac.digest(key, b"Server Key", "sha256"), words, "sha256")
        return {
            "ok": 1.0,
            "conversationId": 1,
            "done": True,
            "payload": b"v=" + base64.b64encode(final),
        }


@contextmanager
def wire(
    answers: Mapping[str, Answer], password: str, *, issued: Issued | None = None, version: int = 25
) -> Iterator[Wire]:
    server = Wire(answers, password, issued=issued, version=version)
    threading.Thread(target=server.serve, daemon=True).start()
    try:
        yield server
    finally:
        server.closing.set()
        with contextlib.suppress(OSError):
            server.listener.shutdown(socket.SHUT_RDWR)
        server.listener.close()
