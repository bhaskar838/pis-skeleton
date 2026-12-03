"""Unit tests for browser-upload helpers and the tusd hook models (no Docker)."""

from __future__ import annotations

import hashlib
import json
import re
import uuid

import pytest
from pydantic import ValidationError

from control_api.files import (
    clean_filename,
    new_ticket,
    new_tus_id,
    reject,
    ticket_digest,
    tus_id_from_hook,
)
from control_api.schemas import TusHook, UploadTicketIn

# Characters tusd accepts in an upload ID (and never "/" at either end).
TUS_ID_RE = re.compile(r"^[A-Za-z0-9\-._~%!$'()*+,;=/:@]+$")


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("members.xlsx", "members.xlsx"),
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\me\\Desktop\\Members 2026.csv", "Members 2026.csv"),
        ("  spaced \t  out\n.csv  ", "spaced out .csv"),
        ("...hidden", "hidden"),
        ("trailing...", "trailing"),
        ("invoice\u202excod.exe", "invoicexcod.exe"),
        ("nul\x00byte\x1f.txt", "nulbyte.txt"),
        ("cafe\u0301.csv", "caf\u00e9.csv"),
    ],
)
def test_clean_filename(raw: str, clean: str) -> None:
    assert clean_filename(raw) == clean


@pytest.mark.parametrize("raw", ["", "   ", "dir/", "...", "\x00\x01", "\u202e"])
def test_clean_filename_rejects_empty_names(raw: str) -> None:
    with pytest.raises(ValueError, match="empty"):
        clean_filename(raw)


def test_clean_filename_truncates_but_keeps_the_extension() -> None:
    out = clean_filename("a" * 400 + ".xlsx")
    assert len(out) == 255 and out.endswith(".xlsx")
    no_ext = clean_filename("b" * 400)
    assert no_ext == "b" * 255
    long_ext = clean_filename("c" * 300 + "." + "d" * 40)
    assert len(long_ext) == 255


def test_tickets_are_random_and_only_the_digest_is_kept() -> None:
    t1, d1 = new_ticket()
    t2, _ = new_ticket()
    assert t1 != t2 and len(t1) >= 43
    assert d1 == hashlib.sha256(t1.encode()).digest() == ticket_digest(t1)


def test_tus_ids_are_ours_and_valid_for_tusd() -> None:
    uid = uuid.uuid4()
    a, b = new_tus_id(uid), new_tus_id(uid)
    assert a != b and a.startswith(f"{uid}-")
    assert TUS_ID_RE.fullmatch(a) and not a.startswith("/") and not a.endswith("/")
    assert "+" not in a  # tusd's S3 store appends "+<multipart id>"
    assert tus_id_from_hook(f"{a}+abc.def") == a
    assert tus_id_from_hook(a) == a


def test_reject_builds_a_tusd_response_with_a_problem_body() -> None:
    out = reject(403, "invalid-upload-ticket", "nope")
    assert out["RejectUpload"] is True
    http = out["HTTPResponse"]
    assert http["StatusCode"] == 403
    assert http["Header"] == {"Content-Type": "application/problem+json"}
    body = json.loads(http["Body"])
    assert (
        body["status"] == 403 and body["type"].endswith("/invalid-upload-ticket") and body["detail"] == "nope"
    )


def test_ticket_request_cleans_input() -> None:
    body = UploadTicketIn(filename="x/../Report.CSV", size=10, content_type="Text/CSV; charset=utf-8")
    assert body.filename == "Report.CSV"
    assert body.content_type == "text/csv"
    assert UploadTicketIn(filename="a", size=1, content_type="not a type").content_type is None
    assert UploadTicketIn(filename="a", size=1).content_type is None


@pytest.mark.parametrize(
    "bad",
    [
        {"filename": "a", "size": 0},
        {"filename": "a", "size": -1},
        {"filename": "", "size": 1},
        {"filename": "/", "size": 1},
        {"filename": "a", "size": 1, "extra": True},
        {"filename": "a", "size": 1, "source_id": "not-a-uuid"},
    ],
)
def test_ticket_request_rejects_bad_input(bad: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        UploadTicketIn.model_validate(bad)


def test_tusd_hook_parsing_tolerates_nulls_and_extra_fields() -> None:
    raw = {
        "Type": "pre-create",
        "Event": {
            "Upload": {
                "ID": "",
                "Size": 12,
                "SizeIsDeferred": False,
                "Offset": 0,
                "MetaData": None,
                "IsPartial": False,
                "IsFinal": False,
                "PartialUploads": None,
                "Storage": None,
                "Future": "field",
            },
            "HTTPRequest": {"Method": "POST", "URI": "/v1/tus/", "RemoteAddr": "10.0.0.1:1", "Header": {}},
        },
    }
    hook = TusHook.model_validate(raw)
    assert hook.type == "pre-create"
    assert hook.event.upload.size == 12 and hook.event.upload.metadata == {}
    assert hook.event.upload.storage is None
    finished = TusHook.model_validate(
        {
            "Type": "post-finish",
            "Event": {
                "Upload": {"ID": "x+y", "Storage": {"Type": "s3store", "Bucket": "b", "Key": "staging/x"}}
            },
        }
    )
    assert finished.event.upload.storage is not None
    assert finished.event.upload.storage.key == "staging/x"
