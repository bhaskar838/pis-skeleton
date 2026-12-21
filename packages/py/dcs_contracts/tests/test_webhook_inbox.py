"""The webhook inbox (ADR-0127): where control-api keeps a hook and the document it writes, read back by the acquire
worker exactly; anything else is refused."""

from __future__ import annotations

import json

import pytest

from dcs_contracts.workflows import (
    inbox_document,
    inbox_key,
    inbox_prefix,
    read_inbox_document,
    webhook_workflow_id,
)


def test_a_hook_is_kept_in_its_sources_inbox_under_the_staging_prefix() -> None:
    assert inbox_prefix("staging/", "t_abc", "s-1") == "staging/hooks/t_abc/s-1/"
    assert inbox_key("staging/", "t_abc", "s-1", "ff" * 32) == f"staging/hooks/t_abc/s-1/{'ff' * 32}.json"
    assert webhook_workflow_id("t_abc", "s-1") == "wf:webhook:t_abc:s-1"


def test_the_document_keeps_the_bodys_bytes_exactly() -> None:
    body = b'{"amount": 1.10, "note": "caf\\u00e9"}\n\x00'
    raw = inbox_document(body, {"x-sig": "ab"}, "2026-12-20T09:00:00+00:00")
    assert read_inbox_document(raw) == (body, {"x-sig": "ab"}, "2026-12-20T09:00:00+00:00")


@pytest.mark.parametrize(
    "raw",
    [
        b"not json",
        json.dumps([]).encode(),
        json.dumps({"v": 2, "received_at": "x", "headers": {}, "body": ""}).encode(),
        json.dumps({"v": 1, "received_at": "x", "headers": {"a": 1}, "body": ""}).encode(),
        json.dumps({"v": 1, "received_at": "x", "headers": {}, "body": 5}).encode(),
        json.dumps({"v": 1, "received_at": "x", "headers": {}, "body": "***"}).encode(),
        json.dumps({"v": 1, "headers": {}, "body": ""}).encode(),
    ],
    ids=[
        "not-json",
        "a-list",
        "another-version",
        "a-header-not-text",
        "a-body-not-text",
        "a-body-not-base64",
        "no-time",
    ],
)
def test_anything_else_is_refused(raw: bytes) -> None:
    with pytest.raises(ValueError):
        read_inbox_document(raw)
