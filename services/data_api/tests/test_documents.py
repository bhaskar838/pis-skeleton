"""Document routes against a real tenant DB (P1-T7e, ADR-0029): list, detail with tables, text in reading order,
search in any script, permissions."""

from __future__ import annotations

import re
from typing import Any

import pytest

from control_api.registry import RegistryActivities
from control_api.testing import seed_document

pytestmark = pytest.mark.integration

REPORT: list[tuple[int | None, str, int | None, str]] = [
    (1, "title", None, "Quarterly report"),
    (1, "section_header", 1, "Sales by region"),
    (1, "text", None, "Sales grew in the north while the south held steady."),
    (2, "text", None, "धन्यवाद, आपका बिल ₹4711 है।"),
    (2, "list_item", None, "Invoices are due within thirty days."),
]
MEMO: list[tuple[int | None, str, int | None, str]] = [
    (None, "title", None, "Memo on invoices"),
    (None, "text", None, "Late invoices carry interest in the north office."),
]


@pytest.fixture(scope="module")
async def workspace(control: Any, s3_client: Any) -> dict[str, Any]:
    token, org = await control.signup("Reader Co", "IN")
    registry = RegistryActivities(
        control.settings, s3_client, control.state.workflows.activities.role_password
    )
    report = await seed_document(registry, s3_client, org, REPORT)
    memo = await seed_document(
        registry, s3_client, org, MEMO, file="memos.zip", unit=None, archive_member="2024/memo.docx"
    )
    return {"token": token, "org": org, "report": report, "memo": memo}


def owner(control: Any, ws: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = control.auth(ws["token"], ws["org"]["id"])
    return headers


async def member(control: Any, ws: dict[str, Any], role: str) -> dict[str, str]:
    token, email = await control.user(mfa=True)
    r = await control.client.post(
        f"/v1/orgs/{ws['org']['id']}/invites", json={"email": email, "role": role}, headers=owner(control, ws)
    )
    assert r.status_code == 201, r.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text)
    assert invite is not None
    accepted = await control.client.post(f"/v1/invites/{invite.group(1)}/accept", headers=control.auth(token))
    assert accepted.status_code == 200, accepted.text
    headers: dict[str, str] = control.auth(token, ws["org"]["id"])
    return headers


def marked(snippet: str) -> list[str]:
    return re.findall("\x02(.*?)\x03", snippet)


async def test_documents_are_listed_newest_first_with_a_cursor(
    control: Any, data: Any, workspace: dict[str, Any]
) -> None:
    h, report, memo = owner(control, workspace), workspace["report"], workspace["memo"]
    everything = (await data.client.get("/v1/documents", headers=h)).json()
    assert [d["id"] for d in everything["items"]] == [memo.document_id, report.document_id]
    first = everything["items"][1]
    assert (first["title"], first["file"], first["archive_member"], first["unit"]) == (
        "Quarterly report",
        "report.pdf",
        None,
        "page",
    )
    assert (first["page_count"], first["block_count"], first["chunk_count"], first["truncated"]) == (
        2,
        5,
        5,
        False,
    )
    assert (first["dataset_id"], first["batch_id"]) == (report.text_dataset_id, report.batch_id)
    assert (
        everything["items"][0]["archive_member"] == "2024/memo.docx"
        and everything["items"][0]["unit"] is None
    )

    page1 = (await data.client.get("/v1/documents", params={"limit": 1}, headers=h)).json()
    assert [d["id"] for d in page1["items"]] == [memo.document_id] and page1["next_cursor"]
    page2 = (
        await data.client.get("/v1/documents", params={"limit": 1, "cursor": page1["next_cursor"]}, headers=h)
    ).json()
    assert [d["id"] for d in page2["items"]] == [report.document_id] and page2["next_cursor"] is None
    by_batch = (
        await data.client.get("/v1/documents", params={"batch_id": report.batch_id}, headers=h)
    ).json()
    assert [d["id"] for d in by_batch["items"]] == [report.document_id]
    bad = await data.client.get("/v1/documents", params={"cursor": "not-a-cursor"}, headers=h)
    assert bad.status_code == 400 and bad.json()["type"].endswith("bad-cursor")


async def test_a_document_shows_its_tables_and_its_text_in_order(
    control: Any, data: Any, workspace: dict[str, Any]
) -> None:
    h, report = owner(control, workspace), workspace["report"]
    r = await data.client.get(f"/v1/documents/{report.document_id}", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["tables"] == [
        {
            "dataset_id": report.table_dataset_id,
            "name": "page 1 table 1",
            "row_count": 1,
            "source_locator": {"page": 1, "table": 1, "file": "report.pdf"},
        }
    ]
    assert "bronze_uri" not in r.text and "tenants/" not in r.text

    seen, cursor = [], 0
    while cursor is not None:
        page = (
            await data.client.get(
                f"/v1/documents/{report.document_id}/chunks", params={"cursor": cursor, "limit": 2}, headers=h
            )
        ).json()
        seen += page["chunks"]
        cursor = page["next_cursor"]
    assert [c["text"] for c in seen] == [b[3] for b in REPORT]
    assert seen[1] == {
        "ordinal": 2,
        "block": 2,
        "part": 1,
        "page": 1,
        "kind": "section_header",
        "level": 1,
        "text": "Sales by region",
        "locator": "page=1,block=2",
    }
    memo = (await data.client.get(f"/v1/documents/{workspace['memo'].document_id}", headers=h)).json()
    assert [t["source_locator"]["archive_member"] for t in memo["tables"]] == ["2024/memo.docx"]


async def test_an_images_tables_include_its_invoice_fields(
    control: Any, data: Any, s3_client: Any, workspace: dict[str, Any]
) -> None:
    registry = RegistryActivities(
        control.settings, s3_client, control.state.workflows.activities.role_password
    )
    scan = await seed_document(
        registry,
        s3_client,
        workspace["org"],
        [(1, "text", None, "TAX INVOICE")],
        file="bill.jpg",
        parser="images/1",
    )
    r = await data.client.get(f"/v1/documents/{scan.document_id}", headers=owner(control, workspace))
    assert r.status_code == 200, r.text
    assert [(t["dataset_id"], t["name"], t["source_locator"]) for t in r.json()["tables"]] == [
        (scan.table_dataset_id, "page 1 table 1", {"page": 1, "table": 1, "file": "bill.jpg"}),
        (scan.fields_dataset_id, "fields", {"content": "fields", "file": "bill.jpg"}),
    ]


async def test_search_finds_words_in_any_script_and_marks_them(
    control: Any, data: Any, workspace: dict[str, Any]
) -> None:
    h, report, memo = owner(control, workspace), workspace["report"], workspace["memo"]

    async def search(**params: Any) -> dict[str, Any]:
        r = await data.client.get("/v1/documents/search", params=params, headers=h)
        assert r.status_code == 200, r.text
        result: dict[str, Any] = r.json()
        return result

    hindi = await search(q="धन्यवाद")
    assert [(x["document_id"], x["page"], x["locator"]) for x in hindi["hits"]] == [
        (report.document_id, 2, "page=2,block=1")
    ]
    assert marked(hindi["hits"][0]["snippet"]) == ["धन्यवाद"]
    assert hindi["hits"][0]["title"] == "Quarterly report" and hindi["next_offset"] is None

    north = await search(q="NORTH")
    assert {x["document_id"] for x in north["hits"]} == {report.document_id, memo.document_id}
    assert all(marked(x["snippet"]) == ["north"] for x in north["hits"])
    memo_hit = next(x for x in north["hits"] if x["document_id"] == memo.document_id)
    assert (memo_hit["archive_member"], memo_hit["unit"], memo_hit["page"]) == ("2024/memo.docx", None, None)

    phrase = await search(q='"grew in the north"')
    assert [x["document_id"] for x in phrase["hits"]] == [report.document_id]
    excluded = await search(q="north -interest")
    assert [x["document_id"] for x in excluded["hits"]] == [report.document_id]
    either = await search(q="thirty or 4711")
    assert sorted(x["ordinal"] for x in either["hits"]) == [4, 5]
    within = await search(q="invoices", document_id=memo.document_id)
    assert {x["document_id"] for x in within["hits"]} == {memo.document_id}

    def where(hits: list[dict[str, Any]]) -> list[tuple[str, int]]:
        return [(x["document_id"], x["ordinal"]) for x in hits]

    everything = await search(q="invoices")
    assert len(everything["hits"]) == 3 and everything["next_offset"] is None
    pages, offset = [], 0
    while offset is not None:
        page = await search(q="invoices", limit=1, offset=offset)
        pages += where(page["hits"])
        offset = page["next_offset"]
    assert pages == where(everything["hits"])  # pages follow the ranking without gaps or repeats
    assert (await search(q="!!! ---"))["hits"] == []  # no words to look for
    assert (await search(q="nowhere"))["hits"] == []

    for params in ({}, {"q": ""}, {"q": "x" * 501}, {"q": "a", "limit": 51}, {"q": "a", "offset": 1001}):
        assert (await data.client.get("/v1/documents/search", params=params, headers=h)).status_code == 422


@pytest.mark.parametrize("role", ["viewer", "billing"])
async def test_roles_without_studio_read_are_refused(
    control: Any, data: Any, workspace: dict[str, Any], role: str
) -> None:
    h = await member(control, workspace, role)
    ident = workspace["report"].document_id
    for path in (
        "/v1/documents",
        "/v1/documents/search?q=north",
        f"/v1/documents/{ident}",
        f"/v1/documents/{ident}/chunks",
    ):
        r = await data.client.get(path, headers=h)
        assert r.status_code == 403, f"{role} {path} → {r.status_code}"


async def test_an_analyst_can_search_documents(control: Any, data: Any, workspace: dict[str, Any]) -> None:
    h = await member(control, workspace, "analyst")
    r = await data.client.get("/v1/documents/search", params={"q": "steady"}, headers=h)
    assert r.status_code == 200 and len(r.json()["hits"]) == 1


async def test_unknown_documents_are_not_found(control: Any, data: Any, workspace: dict[str, Any]) -> None:
    h = owner(control, workspace)
    unknown = "01900000-0000-7000-8000-000000000000"
    for path in (f"/v1/documents/{unknown}", f"/v1/documents/{unknown}/chunks"):
        assert (await data.client.get(path, headers=h)).status_code == 404
    assert (await data.client.get("/v1/documents/not-a-uuid", headers=h)).status_code == 422
