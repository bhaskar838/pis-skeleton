"""Column signatures and containment (control_api.inclusion, ADR-0054): which columns are signed, samples, Bloom
filters built in DuckDB and read in Python, and the rules that keep a containment. DuckDB in memory, no Docker."""

from __future__ import annotations

import io
import random
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from control_api import inclusion
from control_api.inclusion import Signature
from control_api.profiling import ColumnProfile, DatasetProfile, profile_dataset


class FakeS3:
    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects = objects

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803 - boto3 names
        return {"Body": io.BytesIO(self.objects[Key])}


def profile(
    columns: dict[str, list[str | None]], originals: dict[str, str | None] | None = None
) -> DatasetProfile:
    sink = io.BytesIO()
    pq.write_table(pa.table({k: pa.array(v, type=pa.string()) for k, v in columns.items()}), sink)
    rows = len(next(iter(columns.values())))
    return profile_dataset(
        FakeS3({"p/part-0.parquet": sink.getvalue()}),
        "b",
        [("p/part-0.parquet", 1)],
        row_count=rows,
        originals=originals or {},
        limit_rows=1_000_000,
    )


def signed(p: DatasetProfile) -> dict[str, Signature]:
    return {s.column: s for s in p.signatures}


def column(name: str, kind: str = "text", original: str | None = None, **stats: Any) -> ColumnProfile:
    return ColumnProfile(1, name, original, kind, 0, int(stats.pop("distinct", 100)), stats)


def test_which_columns_may_refer_to_a_key() -> None:
    assert inclusion.may_refer(column("cust_code"))
    assert inclusion.may_refer(column("member_no", "integer", "Member No"))
    assert not inclusion.may_refer(column("qty", "integer", "Qty"))  # a measure
    assert inclusion.may_refer(column("serial", "integer"), is_key=True)
    assert not inclusion.may_refer(column("pan", pii={"class": "sensitive_pii", "because": "values: pan"}))
    assert not inclusion.may_refer(column("notes", semantic={"type": "free_text", "by": "values"}))
    assert not inclusion.may_refer(column("status", distinct=3))
    assert not inclusion.may_refer(column("long", avg_length=80.0))
    assert not inclusion.may_refer(column("joined", "date"))
    assert all(inclusion.bloom_bits(n) % 64 == 0 for n in (0, 1, 7, 1000, 123_457))


def test_samples_are_md5_hashes_of_distinct_values() -> None:
    con = duckdb.connect()
    for v in ("C00001", "Ünïcode ₹", ""):  # the stored hash is DuckDB's md5_number
        assert inclusion.value_hash(v) == con.execute("SELECT md5_number($v)", {"v": v}).fetchone()[0]
    values = [f"C{i:05d}" for i in range(5000)]
    p = profile({"code": [*values, "c00001", None]})  # upper case: "c00001" is "C00001"
    s = signed(p)["code"]
    hashes = [int.from_bytes(s.sample[i : i + 16], "big") for i in range(0, len(s.sample), 16)]
    assert s.sampled == inclusion.SAMPLE_SIZE and hashes == sorted(set(hashes))
    assert set(hashes) <= {inclusion.value_hash(v) for v in values}
    assert s.bloom is not None and len(s.bloom) * 8 == inclusion.bloom_bits(s.distinct)
    small = signed(profile({"code": ["a1", "A2", "A3", "A4", "A5", "A5", None]}))["code"]
    assert sorted(int.from_bytes(small.sample[i : i + 16], "big") for i in range(0, 80, 16)) == sorted(
        inclusion.value_hash(v) for v in ("A1", "A2", "A3", "A4", "A5")
    )  # every distinct value of a small column, no blanks


def test_filters_hold_their_own_values_and_few_others() -> None:
    codes = [f"C{i:06d}" for i in range(20_000)]
    key = signed(profile({"code": codes}))["code"]
    assert key.bloom is not None
    assert inclusion.contained(key.sample, key.bloom) == key.sampled  # Python reads what DuckDB wrote
    others = signed(profile({"code": [f"X{i:06d}" for i in range(20_000)]}))["code"]
    assert inclusion.contained(others.sample, key.bloom) / others.sampled < 0.03  # about 1 % false positives


def test_containment_of_references_in_keys() -> None:
    rnd = random.Random(5)
    n = 3000
    codes = [f"C{i:05d}" for i in range(n)]
    customers = profile(
        {
            "code": codes,
            "member_id": [str(i + 1) for i in range(n)],
            "pan": [f"ABCP{chr(65 + i % 26)}{i:04d}F" for i in range(n)],
        },
        {"code": "Customer Code", "member_id": "Member ID", "pan": "PAN"},
    )
    orders = profile(
        {
            "order_no": [f"SO-{i}" for i in range(2 * n)],
            "cust_code": [rnd.choice(codes[: n // 2]).lower() for _ in range(2 * n)],
            "qty": [str(rnd.randint(1, 50)) for _ in range(2 * n)],
            "branch_no": [str(rnd.randint(1, 30)) for _ in range(2 * n)],
            "member_no": [str(rnd.randint(1, n)) for _ in range(2 * n)],
            "half": [rnd.choice(codes) if i % 2 else f"Z{i}" for i in range(2 * n)],
        },
        {"cust_code": "Cust Code", "branch_no": "Branch No", "member_no": "Member No"},
    )
    keys, refs = signed(customers), signed(orders)
    assert "pan" not in keys and "qty" not in refs  # sensitive data and measures get no signature
    assert keys["member_id"].dense and not keys["code"].dense
    assert refs["order_no"].bloom is not None and refs["cust_code"].bloom is None
    assert inclusion.containment(refs["cust_code"], keys["code"]) == 1.0  # c00012 is C00012
    assert inclusion.containment(refs["member_no"], keys["member_id"]) == 1.0  # shares "member"
    assert (
        inclusion.containment(refs["branch_no"], keys["member_id"]) is None
    )  # 1 to 30 sits in any numbering
    assert inclusion.contained(refs["branch_no"].sample, keys["member_id"].bloom or b"") == 30
    assert inclusion.containment(refs["cust_code"], keys["member_id"]) is None
    assert inclusion.containment(refs["half"], keys["code"]) is None  # below 90 %
    assert inclusion.containment(refs["order_no"], keys["code"]) is None  # more values than the key holds


def test_too_few_values_say_nothing() -> None:
    key = Signature("code", "text", ("code",), 100, b"", bytes(8))
    few = Signature("ref", "text", ("ref",), 4, bytes(16 * 4))
    assert not inclusion.plausible(few, key)
