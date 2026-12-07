"""The job protocol between parse-worker and the parse sandbox (P1-T3b, plan D2, ADR-0013).

One connection over a Unix socket per job. Messages are **frames**: a 4-byte big-endian length, then UTF-8 JSON
(at most 16 MiB). Raw bytes follow a frame only where it declares their exact size::

    worker → sandbox   {"op": "parse", "parser": "<name>", "sniff": {...}, "size": N[, "memo": {"kind": K, "size": M}]
                        [, "ocr": ["eng", ...]]}
    sandbox → worker   {"ready": true}                      or  {"ok": false, "reason": ..., "detail": ...}
    worker → sandbox   N bytes: the file                    then M bytes: a dBase table's memo file, if declared
    sandbox → worker   {"ok": true, "datasets": [...]}      then every part's bytes, in order, part.bytes each
                       or {"ok": false, "reason": ..., "detail": ...}

    worker → sandbox   {"op": "expand", "sniff": {...}, "size": N, "limits": {"entries": E, "bytes": B}}
    sandbox → worker   {"ready": true}                      or  {"ok": false, "reason": ..., "detail": ...}
    worker → sandbox   N bytes: the archive
    sandbox → worker   {"ok": true, "expansion": {...}}     then every extracted member's bytes, in order
                       or {"ok": false, "reason": ..., "detail": ...}

    worker → sandbox   {"op": "selfcheck"}
    sandbox → worker   {"uid": ..., "isolated": true, ...}

The sandbox handles hostile files, so the worker treats everything it sends back as untrusted: frames are size
capped, dataset descriptions are validated, part names must match the writer's patterns and every part is hashed
again before upload (``bronze_store``). An expansion (one archive level, ADR-0024) is validated the same way
(``formats.archive.expansion_from_dict``): member files are ``m000001``…, never names from the archive, and the
counts must fit the limits the worker sent. A memo file (P1-T6a: ``SALES.FPT`` beside ``SALES.DBF`` in an archive;
P1-T7d: the copybook ``CUSTOMERS.CPY`` beside ``CUSTOMERS.DAT``) is written by the sandbox as ``memo.fpt``,
``memo.dbt`` or ``memo.cpy`` in the job directory: the kind is checked against ``MEMO_KINDS``, the name never comes
from the client. ``ocr`` lists the Tesseract languages of a documents or images job (ADR-0040); the server only
checks that each is shaped like a language code.
"""

from __future__ import annotations

import asyncio
import json
import struct
from typing import Any

MAX_FRAME = 16 * 1024 * 1024
CHUNK = 1024 * 1024
MEMO_KINDS = ("fpt", "dbt", "cpy")  # FoxPro and dBase memo files; a fixed-width file's copybook (ADR-0033)
_LEN = struct.Struct(">I")

# Reason codes the sandbox adds to the parsers' own (shown to the customer, SPEC §5.12).
PARSE_FAILED = "PARSE_FAILED"  # the parser crashed or hit a resource limit
PARSE_TIMEOUT = "PARSE_TIMEOUT"
BAD_REQUEST = "BAD_REQUEST"  # a worker bug: unknown parser, malformed request


class ProtocolError(Exception):
    """The other side broke the protocol (bad frame, early end of stream)."""


async def read_frame(reader: asyncio.StreamReader, limit: int = MAX_FRAME) -> dict[str, Any]:
    try:
        (size,) = _LEN.unpack(await reader.readexactly(_LEN.size))
        if size > limit:
            raise ProtocolError(f"frame of {size} bytes exceeds {limit}")
        payload = await reader.readexactly(size)
    except asyncio.IncompleteReadError as exc:
        raise ProtocolError("connection closed in the middle of a frame") from exc
    try:
        value = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError("frame is not JSON") from exc
    if not isinstance(value, dict):
        raise ProtocolError("frame is not a JSON object")
    return value


async def write_frame(writer: asyncio.StreamWriter, value: dict[str, Any]) -> None:
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    if len(payload) > MAX_FRAME:
        raise ProtocolError("frame too large")
    writer.write(_LEN.pack(len(payload)) + payload)
    await writer.drain()


def failure(reason: str, detail: str = "") -> dict[str, Any]:
    return {"ok": False, "reason": reason, "detail": detail}
