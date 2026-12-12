"""The tool's stdout as protocol lines (ADR-0083, ADR-0086): only progress and log lines pass; the rest is counted."""

from __future__ import annotations

import json

import pytest

from sandbox_launcher import runs
from sandbox_launcher.runs import Lines

PROGRESS = b'{"type":"progress","pct":10,"msg":"reading"}'
LOG = b'{"type":"log","level":"info","msg":"done"}'


def test_lines_split_across_chunks_pass_whole() -> None:
    lines = Lines()
    assert lines.feed(PROGRESS[:7]) == []
    found = lines.feed(PROGRESS[7:] + b"\n" + LOG[:5])
    assert found == [{"event": "line", "line": {"type": "progress", "pct": 10, "msg": "reading"}}]
    assert lines.feed(LOG[5:]) == []
    assert lines.close() == [{"event": "line", "line": {"type": "log", "level": "info", "msg": "done"}}]
    assert (lines.accepted, lines.rejected) == (2, 0)


@pytest.mark.parametrize(
    "raw",
    [
        b"hello world",
        b'{"type":"result","data":[1,2,3]}',
        b'{"type":"progress","pct":101,"msg":""}',
        b'{"type":"log","level":"info","msg":"x","extra":1}',
        b"\xff\xfe not utf-8",
        b"[]",
    ],
)
def test_anything_else_is_counted_never_passed(raw: bytes) -> None:
    lines = Lines()
    assert lines.feed(raw + b"\n") == [] and lines.close() == []
    assert lines.rejected == 1


def test_blank_lines_and_carriage_returns() -> None:
    lines = Lines()
    assert len(lines.feed(LOG + b"\r\n")) == 1
    assert lines.feed(b"\n") == [] and lines.rejected == 1  # an empty line is no protocol line
    assert lines.close() == [] and lines.rejected == 1  # nothing left over: not counted again


def test_an_overlong_line_is_skipped_to_its_end_without_buffering_it() -> None:
    lines = Lines()
    lines.feed(b"x" * 3000)
    lines.feed(b"y" * 3000)  # past 4 KiB: dropped, and the rest of the line too
    assert lines._buffer == b""
    assert lines.feed(b"z" * 10 + b"\n" + LOG + b"\n") == [{"event": "line", "line": json.loads(LOG)}]
    assert lines.rejected == 1


def test_an_overlong_line_at_the_end_is_counted() -> None:
    lines = Lines()
    lines.feed(b"x" * 5000)
    assert lines.close() == [] and lines.rejected == 1


def test_a_chatty_tool_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runs, "MAX_LINES", 3)
    lines = Lines()
    found = lines.feed((LOG + b"\n") * 5)
    assert len(found) == 3 and (lines.accepted, lines.rejected) == (3, 2)
