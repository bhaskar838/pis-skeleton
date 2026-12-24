"""What DCS asks about a folder on a paired machine, and what it makes of the answer (P5-T5d, ADR-0168), without a
database."""

from __future__ import annotations

import dataclasses
import io
import threading
import zipfile
from datetime import UTC, datetime
from typing import Any

import pytest

from acquire_worker.activities import MAX_UPLOAD_MB, MB
from acquire_worker.bridge import GIB, MAX_GIB, Asking, BridgeBundle, BridgeFile, Piece, bundled
from acquire_worker.folders import FILES, FOLDER_READERS, FolderReader
from acquire_worker.testing import collected
from acquire_worker.worker import READERS
from dcs_contracts.bridge.v1 import bridge_pb2 as pb

READER = FolderReader("files")
FOLDER = "0197d1c2-0000-7000-8000-00000000b003"
JOB = "0197d1c2-0000-7000-8000-000000000005"
PANEL = {FILES: 500, MAX_UPLOAD_MB: 1024, MAX_GIB: 20}


def asking(state: dict[str, Any] | None = None, **panel: int) -> Asking:
    return Asking({}, state, datetime(2026, 12, 24, tzinfo=UTC), PANEL | panel, FOLDER)


def test_both_kinds_of_folder_are_read() -> None:
    assert [READERS[r.adapter] for r in FOLDER_READERS] == list(FOLDER_READERS)
    assert {r.adapter for r in FOLDER_READERS} == {"files", "report_spool"}


def test_a_job_names_the_last_one_dcs_has_the_files_of() -> None:
    first = READER.job(asking()).collect_files
    assert first.resend and first.last_kept_job_id == "" and first.max_files == 500
    state = READER.remember(asking(), pb.Job(), pb.JobFinished(job_id=JOB))
    later = READER.job(asking(dict(state))).collect_files
    assert not later.resend and later.last_kept_job_id == JOB


@pytest.mark.parametrize(
    "state", [{"resource": "another", "job": JOB}, {"resource": FOLDER}, {"resource": FOLDER, "job": 7}, {}]
)
def test_another_folder_is_read_from_the_beginning(state: dict[str, Any]) -> None:
    spec = READER.job(asking(state)).collect_files
    assert spec.resend and spec.last_kept_job_id == ""


def test_a_file_is_never_asked_for_that_dcs_would_not_take() -> None:
    upload = READER.job(asking()).collect_files
    assert upload.max_bytes == 20 * GIB and GIB - 2 * MB < upload.max_file_bytes < GIB
    read = READER.job(asking(**{MAX_UPLOAD_MB: 20_480, MAX_GIB: 1})).collect_files
    assert read.max_file_bytes < read.max_bytes == GIB


def test_each_file_goes_by_its_own_name_and_a_table_with_its_memo_file() -> None:
    finished, _ = collected(
        JOB,
        ("Stock.csv", b"1"),
        ("SALES.DBF", b"2"),
        ("sales.fpt", b"3"),
        ("a.dbt", b"4"),
        ("stock.csv", b"5"),
    )
    stock, sales, lone, other = READER.files(finished)
    assert isinstance(stock, BridgeFile) and stock.name == "Stock.csv" and stock.media_type is None
    assert isinstance(sales, BridgeBundle) and (sales.name, sales.media_type) == ("SALES.zip", None)
    assert [m.name for m in sales.members] == ["SALES.DBF", "sales.fpt"]
    assert (lone.name, other.name) == ("a.dbt", "stock.csv")


def test_a_table_is_packed_as_a_zip_like_any_other() -> None:
    finished, pieces = collected(JOB, ("sales.dbf", b"table"), ("sales.fpt", b"memo"))
    [bundle] = READER.files(finished)
    assert isinstance(bundle, BridgeBundle)
    out, known = (
        io.BytesIO(),
        {i: Piece(p.size_bytes, p.sha256, "none") for i, p in enumerate(finished.parts)},
    )
    bundled(bundle, known, lambda i: pieces[i][0], out, threading.Event())
    with zipfile.ZipFile(out) as read:
        assert {n: read.read(n) for n in read.namelist()} == {"sales.dbf": b"table", "sales.fpt": b"memo"}


def test_a_memo_file_belongs_to_the_table_before_it_alone() -> None:
    finished, _ = collected(
        JOB, ("a.dbf", b"1"), ("b.fpt", b"2"), ("c.dbf", b"3"), ("c.dbt", b"4"), ("c.fpt", b"5")
    )
    assert [f.name for f in READER.files(finished)] == ["a.dbf", "b.fpt", "c.zip", "c.fpt"]


def test_an_answer_about_something_else_is_refused() -> None:
    finished, _ = collected(JOB, ("a.csv", b"1"))
    finished.parts[0].tally_export.masters = pb.TALLY_MASTER_LEDGERS
    with pytest.raises(ValueError, match="no file"):
        READER.files(finished)
    assert READER.files(pb.JobFinished()) == []


def test_a_reader_says_which_of_the_panels_values_it_reads() -> None:
    assert dataclasses.replace(READER).panel == tuple(PANEL)
