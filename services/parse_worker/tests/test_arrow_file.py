"""The lengths of an Arrow IPC file, checked before pyarrow allocates them (P1-T14)."""

from __future__ import annotations

import struct
from collections.abc import Callable
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.feather as feather
import pytest

from parse_worker.formats.arrow_file import BODY_LENGTH_DIFFERS, OVERSTATED, damaged_lengths

CARTS = Path(__file__).parents[3] / "fixtures/corpus/b_kesari_naturals/abandoned_carts.feather"
ROWS = 10_000
HUGE = struct.pack("<q", 1 << 40)


def table() -> pa.Table:
    """Zeros (which compress well), text, and a dictionary column whose dictionary is 6,000 int64 zeros."""
    channel = pa.DictionaryArray.from_arrays(
        pa.array(np.arange(ROWS) % 6_000, pa.int32()), pa.array(np.zeros(6_000))
    )
    return pa.table(
        {"zero": np.zeros(ROWS, dtype=np.int64), "name": [f"n{i % 7}" for i in range(ROWS)], "ch": channel}
    )


def write(path: Path, compression: str | None = None, *, batches: int = 2, legacy: bool = False) -> bytes:
    options = pa.ipc.IpcWriteOptions(compression=compression, use_legacy_format=legacy)
    data = table()
    with pa.OSFile(str(path), "wb") as sink, pa.ipc.new_file(sink, data.schema, options=options) as writer:
        for batch in data.to_batches(max_chunksize=-(-ROWS // batches) if batches else ROWS)[:batches]:
            writer.write_batch(batch)
    return path.read_bytes()


def check(tmp_path: Path, data: bytes) -> str | None:
    path = tmp_path / "damaged.arrow"
    path.write_bytes(data)
    return damaged_lengths(path)


@pytest.mark.parametrize(
    "make",
    [
        lambda path: write(path),
        lambda path: write(path, "lz4"),
        lambda path: write(path, "zstd"),
        lambda path: write(path, batches=0),
        lambda path: write(path, legacy=True),
        lambda path: feather.write_feather(table(), str(path)),  # pandas' default: LZ4
        lambda path: path.write_bytes(CARTS.read_bytes()),
    ],
    ids=["plain", "lz4", "zstd", "no-batches", "legacy", "feather", "corpus"],
)
def test_real_files_pass(tmp_path: Path, make: Callable[[Path], object]) -> None:
    path = tmp_path / "real.arrow"
    make(path)
    assert damaged_lengths(path) is None
    pa.ipc.open_file(pa.OSFile(str(path))).read_all().validate(full=True)  # and pyarrow reads them


def test_the_fuzzers_damaged_feather_file(tmp_path: Path) -> None:
    # Found by the damaged-file fuzzer (P1-T14): one byte of a vtable moved the batch's body length onto other
    # bytes; with field projection pyarrow allocated the 96 GB they gave before comparing it with the footer.
    data = bytearray(CARTS.read_bytes())
    assert data[698] == 0x0C
    data[698] = 0x04
    assert check(tmp_path, bytes(data)) == BODY_LENGTH_DIFFERS


def test_a_message_whose_body_length_differs_from_the_footer(tmp_path: Path) -> None:
    data = write(tmp_path / "one.arrow", batches=1)
    reader = pa.ipc.MessageReader.open_stream(pa.BufferReader(data[8:]))
    body = [message.body.size for message in reader if message.type == "record batch"]
    length = struct.pack("<q", body[0])
    assert data.count(length) == 2  # the message's metadata, then the footer's block
    assert check(tmp_path, data.replace(length, HUGE, 1)) == BODY_LENGTH_DIFFERS


@pytest.mark.parametrize("compression", ["lz4", "zstd"])
@pytest.mark.parametrize(
    "uncompressed",
    [ROWS // 2 * 8, 6_000 * 8],  # a batch's zeros; the dictionary's
    ids=["record-batch", "dictionary"],
)
def test_a_compressed_buffer_claiming_more_than_its_codec_produces(
    tmp_path: Path, compression: str, uncompressed: int
) -> None:
    data = write(tmp_path / "packed.arrow", compression)
    claim = struct.pack("<q", uncompressed)
    assert claim in data
    assert check(tmp_path, data.replace(claim, HUGE, 1)) == OVERSTATED
    assert check(tmp_path, data.replace(claim, struct.pack("<q", -1), 1)) is None  # stored as it is


@pytest.mark.parametrize(
    "damage",
    [
        lambda data: data[:-3],  # no magic at the end
        lambda data: data[:-10] + struct.pack("<i", len(data)) + data[-6:],  # a footer longer than the file
        lambda data: data[:-10] + struct.pack("<i", 0) + data[-6:],
        lambda data: b"ARROW1",
    ],
    ids=["truncated", "footer-past-start", "no-footer", "magic-only"],
)
def test_no_verdict_where_arrow_stops_on_its_own(tmp_path: Path, damage: Callable[[bytes], bytes]) -> None:
    data = damage(write(tmp_path / "real.arrow"))
    assert check(tmp_path, data) is None
    with pytest.raises((pa.ArrowException, OSError)):
        pa.ipc.open_file(pa.BufferReader(data)).read_all()
