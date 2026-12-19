"""The landing file: every page as received, in order, zstd-compressed (ADR-0116 §7)."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import pyarrow as pa
import pytest

from dcs_connector_sdk.landing import LandedPage, LandingError, LandingWriter, page_line, read_landing
from dcs_connector_sdk.types import Page


def _zst(path: Path, data: bytes) -> Path:
    with pa.output_stream(str(path), compression="zstd") as out:
        out.write(data)
    return path


def test_pages_land_as_received_and_read_back_in_order(tmp_path: Path) -> None:
    path = tmp_path / "orders.jsonl.zst"
    pages = [
        Page(
            "orders",
            1,
            200,
            "application/json",
            b'{"data": [{"id": "ord_1", "note": "line\\nbreak"}],\n "total": 2}',
        ),
        Page("orders", 2, 200, "application/json; charset=utf-8", '{"city": "Pune ₹"}'.encode()),
        Page("orders", 3, 200, "application/octet-stream", b"\xff\xfe not utf-8"),
    ]
    with LandingWriter(path) as writer:
        for page in pages:
            writer.write(page)
    landed = writer.close()
    assert landed.pages == 3 and landed.bytes == path.stat().st_size
    assert landed.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert path.read_bytes()[:4] == b"\x28\xb5\x2f\xfd"  # a zstd frame
    assert list(read_landing(path)) == [
        LandedPage(p.stream, p.sequence, p.status, p.content_type, p.body) for p in pages
    ]


def test_a_line_holds_the_text_or_its_base64_and_nothing_about_the_request() -> None:
    line = json.loads(page_line(Page("orders", 1, 200, "application/json", b"{}")))
    assert line == {
        "v": 1,
        "stream": "orders",
        "page": 1,
        "status": 200,
        "content_type": "application/json",
        "body": "{}",
    }
    binary = json.loads(page_line(Page("orders", 2, 200, "x", b"\xff")))
    assert binary["body_base64"] == base64.b64encode(b"\xff").decode() and "body" not in binary


def test_a_closed_writer_takes_no_more_pages(tmp_path: Path) -> None:
    writer = LandingWriter(tmp_path / "x.jsonl.zst")
    writer.close()
    with pytest.raises(LandingError, match="closed"):
        writer.write(Page("orders", 1, 200, "x", b"{}"))
    assert writer.close().pages == 0  # closing twice is harmless


@pytest.mark.parametrize(
    ("data", "says"),
    [
        (b"not json\n", "line 1 is not a landing line"),
        (b'{"v": 2, "body": ""}\n', "unknown landing version"),
        (b'["v", 1]\n', "unknown landing version"),
        (b'{"v": 1, "stream": "orders"}\n', "no body"),
        (b'{"v": 1, "body": "{}"}\n', "needs its stream"),
        (
            b'{"v": 1, "body": "{}", "stream": "s", "page": "one", "status": 200, "content_type": "x"}\n',
            "needs its",
        ),
    ],
)
def test_a_landing_file_this_sdk_did_not_write_is_refused(tmp_path: Path, data: bytes, says: str) -> None:
    with pytest.raises(LandingError, match=says):
        list(read_landing(_zst(tmp_path / "bad.jsonl.zst", data)))
