"""``registry.index_documents`` against a real tenant DB and S3 (P1-T7e, ADR-0029): a document's text is indexed
once, searchable in any script, capped by the panel, and nothing else in a batch is touched."""

from __future__ import annotations

import uuid
from typing import Any

import asyncpg
import pytest
from temporalio.exceptions import ApplicationError

from control_api.documents import INDEXER_VERSION
from control_api.realtime import MemoryPublisher
from control_api.registry import REGISTRATION_REFUSED, RegistryActivities
from control_api.testing import seed_dataset, seed_document
from dcs_contracts.workflows import IndexDocumentsInput, IndexDocumentsResult

pytestmark = pytest.mark.integration

LONG = " ".join(["revenue"] * 1200)  # 9,599 characters: three chunks
BLOCKS: list[tuple[int | None, str, int | None, str]] = [
    (1, "title", None, "Quarterly report"),
    (1, "section_header", 1, "Sales by region"),
    (1, "text", None, "Sales grew in the north."),
    (2, "text", None, "धन्यवाद, आपका बिल ₹4711 है।"),
    (2, "text", None, LONG),
    (3, "list_item", None, "Closing\x00words"),
]


class Panel:
    def __init__(self, max_chars: int) -> None:
        self.max_chars, self.asked = max_chars, []

    async def get_int(self, key: str) -> int:
        self.asked.append(key)
        return self.max_chars


@pytest.fixture
def events() -> MemoryPublisher:
    return MemoryPublisher()


@pytest.fixture
def registry(control: Any, s3_client: Any, events: MemoryPublisher) -> RegistryActivities:
    return RegistryActivities(
        control.settings, s3_client, control.state.workflows.activities.role_password, events
    )


async def ro(control: Any, cluster: Any, org: dict[str, Any]) -> asyncpg.Connection:
    pw = await control.state.workflows.activities.role_password(org["id"], org["tenant_id"], "ro")
    return await asyncpg.connect(
        host=cluster.host,
        port=cluster.port,
        user=f"{org['tenant_id']}_ro",
        password=pw,
        database=org["tenant_id"],
    )


async def test_a_documents_text_is_indexed_once_and_found_in_any_script(
    control: Any, cluster: Any, s3_client: Any, registry: RegistryActivities, events: MemoryPublisher
) -> None:
    _, org = await control.signup("Index Co", "IN")
    seeded = await seed_document(registry, s3_client, org, BLOCKS, index=False)
    inp = IndexDocumentsInput(org["id"], org["tenant_id"], seeded.batch_id)
    assert await registry.index_documents(inp) == IndexDocumentsResult(seeded.batch_id, 1, 8)
    assert await registry.index_documents(inp) == IndexDocumentsResult(seeded.batch_id, 0, 0)  # a retry

    conn = await ro(control, cluster, org)
    try:
        doc = await conn.fetchrow("SELECT * FROM documents.document")
        chunks = await conn.fetch("SELECT * FROM documents.chunk ORDER BY ordinal")
        hindi = await conn.fetch(
            "SELECT ordinal FROM documents.chunk WHERE tsv @@ websearch_to_tsquery('simple', 'धन्यवाद')"
        )
        bill = await conn.fetch(
            "SELECT ordinal FROM documents.chunk WHERE tsv @@ websearch_to_tsquery('simple', 'बिल')"
        )
        english = await conn.fetch(
            "SELECT ordinal FROM documents.chunk WHERE tsv @@ websearch_to_tsquery('simple', 'SALES north')"
        )
        phrase = await conn.fetch(
            "SELECT ordinal FROM documents.chunk WHERE tsv @@ websearch_to_tsquery('simple', '\"grew in the\"')"
        )
        count = await conn.fetchval("SELECT count(*) FROM documents.document")
    finally:
        await conn.close()
    assert count == 1
    assert str(doc["dataset_id"]) == seeded.text_dataset_id and str(doc["batch_id"]) == seeded.batch_id
    assert (doc["file"], doc["archive_member"], doc["title"], doc["unit"]) == (
        "report.pdf",
        None,
        "Quarterly report",
        "page",
    )
    assert (doc["page_count"], doc["block_count"], doc["chunk_count"], doc["truncated"]) == (3, 6, 8, False)
    assert doc["char_count"] == sum(len(b[3]) for b in BLOCKS)  # the NUL became a space, the length stayed
    assert doc["indexer_version"] == INDEXER_VERSION
    got = [
        (c["ordinal"], c["block"], c["part"], c["page"], c["kind"], c["level"], c["locator"]) for c in chunks
    ]
    assert got == [
        (1, 1, 1, 1, "title", None, "page=1,block=1"),
        (2, 2, 1, 1, "section_header", 1, "page=1,block=2"),
        (3, 3, 1, 1, "text", None, "page=1,block=3"),
        (4, 4, 1, 2, "text", None, "page=2,block=1"),
        (5, 5, 1, 2, "text", None, "page=2,block=2"),
        (6, 5, 2, 2, "text", None, "page=2,block=2"),
        (7, 5, 3, 2, "text", None, "page=2,block=2"),
        (8, 6, 1, 3, "list_item", None, "page=3,block=1"),
    ]
    assert chunks[7]["text"] == "Closing words"
    assert " ".join(c["text"] for c in chunks[4:7]) == LONG
    assert [r["ordinal"] for r in hindi] == [4] and [r["ordinal"] for r in bill] == [4]
    assert [r["ordinal"] for r in english] == [3] and [r["ordinal"] for r in phrase] == [3]

    indexed = [e for _, e in events.events if e["type"] == "documents.indexed"]
    assert indexed == [
        {
            "type": "documents.indexed",
            "batch_id": seeded.batch_id,
            "document_id": str(doc["id"]),
            "dataset_id": seeded.text_dataset_id,
            "chunks": 8,
        }
    ]


async def test_the_panel_limit_cuts_a_long_document(control: Any, cluster: Any, s3_client: Any) -> None:
    panel = Panel(max_chars=40)
    registry = RegistryActivities(
        control.settings,
        s3_client,
        control.state.workflows.activities.role_password,
        None,
        panel,  # type: ignore[arg-type]
    )
    _, org = await control.signup("Capped Co", "IN")
    seeded = await seed_document(registry, s3_client, org, BLOCKS)
    assert panel.asked == ["wheels.documents_index_max_chars"]
    conn = await ro(control, cluster, org)
    try:
        doc = await conn.fetchrow(
            "SELECT truncated, char_count, block_count, chunk_count, id FROM documents.document"
        )
        texts = await conn.fetch("SELECT text FROM documents.chunk ORDER BY ordinal")
    finally:
        await conn.close()
    assert str(doc["id"]) == seeded.document_id
    assert (doc["truncated"], doc["char_count"], doc["block_count"], doc["chunk_count"]) == (True, 40, 3, 3)
    assert [t["text"] for t in texts] == ["Quarterly report", "Sales by region", "Sales gre"]  # 16 + 15 + 9


async def test_flowing_documents_and_archive_members_keep_their_origin(
    control: Any, cluster: Any, s3_client: Any, registry: RegistryActivities
) -> None:
    _, org = await control.signup("Memo Co", "IN")
    blocks: list[tuple[int | None, str, int | None, str]] = [
        (None, "text", None, "Intro"),
        (None, "section_header", 2, "Terms"),
    ]
    seeded = await seed_document(
        registry, s3_client, org, blocks, file="bundle.zip", unit=None, archive_member="memos/terms.docx"
    )
    assert seeded.document_id is not None
    conn = await ro(control, cluster, org)
    try:
        doc = await conn.fetchrow(
            "SELECT file, archive_member, unit, page_count, title FROM documents.document"
        )
        chunks = await conn.fetch("SELECT page, level, locator FROM documents.chunk ORDER BY ordinal")
    finally:
        await conn.close()
    assert tuple(doc) == ("bundle.zip", "memos/terms.docx", None, None, "Terms")
    assert [tuple(c) for c in chunks] == [(None, None, "block=1"), (None, 2, "block=2")]


async def test_an_images_text_is_indexed_and_its_fields_are_not(
    control: Any, cluster: Any, s3_client: Any, registry: RegistryActivities
) -> None:
    _, org = await control.signup("Scan Co", "IN")
    blocks: list[tuple[int | None, str, int | None, str]] = [
        (1, "section_header", 1, "Sharma Traders"),
        (1, "text", None, "TAX INVOICE"),
    ]
    seeded = await seed_document(registry, s3_client, org, blocks, file="bill.jpg", parser="images/1")
    assert seeded.document_id is not None and seeded.fields_dataset_id is not None
    conn = await ro(control, cluster, org)
    try:
        docs = await conn.fetch("SELECT dataset_id, file, unit, title FROM documents.document")
    finally:
        await conn.close()
    assert [tuple(d) for d in docs] == [
        (uuid.UUID(seeded.text_dataset_id), "bill.jpg", "page", "Sharma Traders")
    ]


async def test_only_a_documents_text_is_indexed(
    control: Any, cluster: Any, s3_client: Any, registry: RegistryActivities
) -> None:
    _, org = await control.signup("Tables Co", "IN")
    csv = await seed_dataset(
        registry, s3_client, org, {"text": ["looks like text"], "kind": ["title"]}, profile=False
    )
    result = await registry.index_documents(IndexDocumentsInput(org["id"], org["tenant_id"], csv.batch_id))
    assert result == IndexDocumentsResult(csv.batch_id, 0, 0)  # a CSV with text columns is not a document
    seeded = await seed_document(registry, s3_client, org, BLOCKS[:1])
    conn = await ro(control, cluster, org)
    try:
        datasets = {
            str(r["dataset_id"]) for r in await conn.fetch("SELECT dataset_id FROM documents.document")
        }
    finally:
        await conn.close()
    assert datasets == {seeded.text_dataset_id}  # the document's table dataset is not text


async def test_unreadable_text_is_left_out_and_bad_input_refused(
    control: Any, cluster: Any, s3_client: Any, registry: RegistryActivities
) -> None:
    _, org = await control.signup("Broken Text Co", "IN")
    seeded = await seed_document(registry, s3_client, org, BLOCKS[:2], index=False)
    bucket = control.settings.s3_bucket
    listing = s3_client.list_objects_v2(Bucket=bucket, Prefix=f"tenants/{org['tenant_id']}/bronze/")
    text_part = next(o["Key"] for o in listing["Contents"] if "/t002_text/" in o["Key"])
    s3_client.put_object(Bucket=bucket, Key=text_part, Body=b"PAR1 not parquet at all PAR1")
    result = await registry.index_documents(IndexDocumentsInput(org["id"], org["tenant_id"], seeded.batch_id))
    assert result == IndexDocumentsResult(seeded.batch_id, 0, 0)
    conn = await ro(control, cluster, org)
    try:
        assert (
            await conn.fetchval("SELECT count(*) FROM documents.document") == 0
        )  # rolled back, retried later
    finally:
        await conn.close()

    with pytest.raises(ApplicationError) as caught:
        await registry.index_documents(IndexDocumentsInput(org["id"], org["tenant_id"], "not-a-uuid"))
    assert caught.value.type == REGISTRATION_REFUSED and caught.value.non_retryable
    empty = str(uuid.uuid4())
    assert await registry.index_documents(
        IndexDocumentsInput(org["id"], org["tenant_id"], empty)
    ) == IndexDocumentsResult(empty, 0, 0)
