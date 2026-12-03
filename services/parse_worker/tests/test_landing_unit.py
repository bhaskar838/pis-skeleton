"""Unit tests for landing helpers (no Docker)."""

from __future__ import annotations

import io

from parse_worker.landing import landing_key, read_exact


class TrickleBody:
    """A streaming body that returns at most ``step`` bytes per read, like a slow socket."""

    def __init__(self, data: bytes, step: int) -> None:
        self._buf = io.BytesIO(data)
        self._step = step

    def read(self, amt: int) -> bytes:
        return self._buf.read(min(amt, self._step))


def test_read_exact_fills_whole_parts_from_short_reads() -> None:
    body = TrickleBody(b"abcdefghij", step=3)
    assert read_exact(body, 4) == b"abcd"
    assert read_exact(body, 4) == b"efgh"
    assert read_exact(body, 4) == b"ij"
    assert read_exact(body, 4) == b""


def test_landing_keys_hold_ids_only() -> None:
    key = landing_key("t_abcdefghij", "src-1", "up-1")
    assert key == "tenants/t_abcdefghij/landing/src-1/up-1"
