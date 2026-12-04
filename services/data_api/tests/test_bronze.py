"""Bronze row reader (data_api.bronze): footer index, paging and caches, over an in-memory object store."""

from __future__ import annotations

import io
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from data_api.bronze import BronzeReader, BronzeUnreadableError


def part(first: int, rows: int, group: int) -> bytes:
    table = pa.table(
        {
            "name": pa.array([f"n{first + i}" for i in range(rows)], type=pa.string()),
            "__dcs_row_number": pa.array(range(first, first + rows), type=pa.int64()),
            "__dcs_source_locator": pa.array(
                [f"line={first + i + 1}" for i in range(rows)], type=pa.string()
            ),
        }
    )
    sink = io.BytesIO()
    pq.write_table(table, sink, row_group_size=group)
    return sink.getvalue()


class FakeS3:
    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects, self.lists, self.gets = objects, 0, 0

    def list_objects_v2(self, *, Bucket: str, Prefix: str, **_: Any) -> dict[str, Any]:  # noqa: N803
        self.lists += 1
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        return {"Contents": [{"Key": k, "Size": len(self.objects[k])} for k in keys], "IsTruncated": False}

    def get_object(self, *, Bucket: str, Key: str, Range: str) -> dict[str, Any]:  # noqa: N803
        self.gets += 1
        start, end = (int(x) for x in Range.removeprefix("bytes=").split("-"))
        return {"Body": io.BytesIO(self.objects[Key][start : end + 1])}


def store() -> FakeS3:
    return FakeS3(
        {
            "p/part-00000.parquet": part(1, 5, 2),  # groups of 2, 2, 1
            "p/part-00001.parquet": part(6, 3, 3),
            "p/_SUCCESS": b"",  # not a part
        }
    )


def test_pages_follow_row_numbers_across_groups_and_parts() -> None:
    reader = BronzeReader(store(), "b")
    idx = reader.index("p/")
    assert (idx.rows, idx.columns, idx.starts) == (8, ["name"], [1, 3, 5, 6])
    page = reader.page("p/", 0, 3)
    assert [(r.row_number, r.locator, r.values) for r in page.rows] == [
        (1, "line=2", ["n1"]),
        (2, "line=3", ["n2"]),
        (3, "line=4", ["n3"]),
    ]
    assert (page.next_cursor, page.total) == (3, 8)
    rest = reader.page("p/", 4, 100)
    assert [r.row_number for r in rest.rows] == [5, 6, 7, 8] and rest.next_cursor is None
    assert reader.page("p/", 8, 10).rows == []


def test_indexes_and_row_groups_are_cached() -> None:
    s3 = store()
    reader = BronzeReader(s3, "b", cache_datasets=1, cache_bytes=1)
    reader.page("p/", 0, 2)
    lists, gets = s3.lists, s3.gets
    reader.page("p/", 0, 2)  # the same group again: nothing fetched
    assert (s3.lists, s3.gets) == (lists, gets)
    reader.page("p/", 2, 2)  # another group: the 1-byte budget keeps only the newest
    assert s3.gets > gets and len(reader._groups) == 1
    s3.objects["q/part-00000.parquet"] = part(1, 1, 1)
    reader.index("q/")  # one index at a time: p/ is evicted and listed again
    reader.index("p/")
    assert s3.lists == lists + 2


def test_missing_or_broken_parts() -> None:
    with pytest.raises(BronzeUnreadableError, match="no Bronze parts"):
        BronzeReader(FakeS3({}), "b").index("p/")
    with pytest.raises(BronzeUnreadableError, match="unreadable Bronze part"):
        BronzeReader(FakeS3({"p/part-00000.parquet": b"PAR1 broken PAR1"}), "b").index("p/")


def test_the_client_is_built_on_first_use_only() -> None:
    from data_api.bronze import LazyClient, build_client

    built: list[FakeS3] = []

    def factory() -> FakeS3:
        built.append(store())
        return built[-1]

    lazy = LazyClient(factory)
    assert built == []
    assert lazy.list_objects_v2(Bucket="b", Prefix="p/")["Contents"]
    assert lazy.get_object(Bucket="b", Key="p/_SUCCESS", Range="bytes=0-0")["Body"].read() == b""
    assert len(built) == 1
    client = build_client("http://s3.test:9000", "key", "secret", "us-east-1")  # nothing is contacted yet
    assert isinstance(client, LazyClient)
    assert client._get().meta.endpoint_url == "http://s3.test:9000"
