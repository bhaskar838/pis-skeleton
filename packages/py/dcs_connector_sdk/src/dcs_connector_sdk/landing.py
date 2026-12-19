"""A sync's landing file (P4-T4a2, ADR-0116 §7): every page as received, as zstd-compressed JSON lines.

One line per page, in the order the pages came::

    {"v": 1, "stream": "payments", "page": 1, "status": 200, "content_type": "application/json", "body": "…"}

``body`` is the answer's text exactly (UTF-8); an answer that is not UTF-8 is ``body_base64`` instead. The pages hold
everything the vendor sent, records read before included, so Bronze can be rebuilt from landing without asking the
vendor again. No request URL or header is kept: a query string or a header can hold a key.

The acquire worker writes the file locally and uploads it to the tenant's landing zone (Object Lock), named
``landing/<source>/<stream>/batch=<batch>.jsonl.zst``. ``LandingFile.sha256`` is the stored bytes' digest, which
the manifest's ``checksums.landing`` carries.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Any

import pyarrow as pa

from dcs_connector_sdk.types import Page

LANDING_VERSION = 1
SUFFIX = ".jsonl.zst"


class LandingError(ValueError):
    """A landing file this SDK did not write, or one cut short."""


@dataclass(frozen=True)
class LandingFile:
    path: Path
    pages: int
    bytes: int  # compressed, as stored
    sha256: str  # of the compressed bytes, as stored


@dataclass(frozen=True)
class LandedPage:
    stream: str
    sequence: int
    status: int
    content_type: str
    body: bytes = field(repr=False)


def page_line(page: Page) -> bytes:
    """One page as its landing line (with the newline)."""
    doc: dict[str, Any] = {
        "v": LANDING_VERSION,
        "stream": page.stream,
        "page": page.sequence,
        "status": page.status,
        "content_type": page.content_type,
    }
    try:
        doc["body"] = page.body.decode("utf-8")
    except UnicodeDecodeError:
        doc["body_base64"] = base64.b64encode(page.body).decode("ascii")
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


class LandingWriter:
    """Writes pages to ``path`` (zstd). Use it as a context manager, or call ``close`` once."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.pages = 0
        self._out: Any = pa.output_stream(str(path), compression="zstd")

    def write(self, page: Page) -> None:
        if self._out is None:
            raise LandingError("the landing file is closed")
        self._out.write(page_line(page))
        self.pages += 1

    def close(self) -> LandingFile:
        if self._out is not None:
            self._out.close()
            self._out = None
        digest = hashlib.sha256()
        with self.path.open("rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                digest.update(block)
        return LandingFile(self.path, self.pages, self.path.stat().st_size, digest.hexdigest())

    def __enter__(self) -> LandingWriter:
        return self

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None
    ) -> None:
        self.close()


def read_landing(path: Path) -> Iterator[LandedPage]:
    """The pages of a landing file, in order."""
    with (
        pa.input_stream(str(path), compression="zstd") as raw,
        io.TextIOWrapper(raw, encoding="utf-8") as text,
    ):
        for number, line in enumerate(text, start=1):
            try:
                doc = json.loads(line)
            except ValueError:
                raise LandingError(f"line {number} is not a landing line") from None
            if not isinstance(doc, dict) or doc.get("v") != LANDING_VERSION:
                raise LandingError(f"line {number}: unknown landing version")
            if isinstance(doc.get("body"), str):
                body = doc["body"].encode("utf-8")
            elif isinstance(doc.get("body_base64"), str):
                body = base64.b64decode(doc["body_base64"], validate=True)
            else:
                raise LandingError(f"line {number}: no body")
            try:
                yield LandedPage(
                    str(doc["stream"]), int(doc["page"]), int(doc["status"]), str(doc["content_type"]), body
                )
            except (KeyError, TypeError, ValueError):
                raise LandingError(
                    f"line {number}: a page needs its stream, number, status and type"
                ) from None
