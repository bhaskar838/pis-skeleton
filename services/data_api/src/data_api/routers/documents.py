"""Documents: the tenant's searchable documents store (P1-T7e, ADR-0029).

A document (PDF, Word, slides, HTML; ADR-0028) gives tables, which are datasets like any other, and its text, which
``registry.index_documents`` puts in ``documents.document`` and ``documents.chunk``. These routes list documents,
show one with its tables and its text in reading order, and search the text of every document.

Every route resolves the tenant through ``TenantDep`` (the user's active membership) and reads the tenant's own
database as ``<tenant>_ro``; a document ID from another organisation is simply not found.

**Search** uses Postgres full-text search with the ``simple`` configuration: words are lower-cased and matched
whole, in any language and script, with no stemming and no stop words. The query is read like a web search:
words must all appear, ``"quoted words"`` must appear together, ``or`` offers alternatives and ``-word`` excludes.
Hits are ranked by how often and how closely the words appear. Each hit's snippet marks the matched words between
U+0002 and U+0003, characters that indexed text never contains, so a client can highlight them without trusting
markup.

Permission: ``studio:read`` (owner, admin, data manager, analyst).
"""

from __future__ import annotations

import base64
import binascii
import json
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel
from sqlalchemy import text

from data_api.deps import StateDep, TenantDep
from dcs_common.problem import PROBLEM_RESPONSES, ProblemError, not_found

router = APIRouter(prefix="/v1/documents", tags=["documents"], responses=PROBLEM_RESPONSES)

PERMISSION = "studio:read"
MARK_START, MARK_END = "\x02", "\x03"
MAX_OFFSET = 1000
HEADLINE = 'StartSel=\x02, StopSel=\x03, MaxWords=35, MinWords=15, ShortWord=2, MaxFragments=2, FragmentDelimiter=" … "'


# ---------------------------------------------------------------------------------------- models
class DocumentSummary(BaseModel):
    id: uuid.UUID
    dataset_id: uuid.UUID  # the document's text dataset
    batch_id: uuid.UUID
    source_id: str
    title: str | None
    file: str | None
    archive_member: str | None
    unit: Literal["page", "slide"] | None  # None: a flowing document (Word, ODT, RTF, HTML)
    page_count: int | None
    block_count: int
    chunk_count: int
    char_count: int
    truncated: bool  # longer than the searchable limit; the rest is in the text dataset
    created_at: datetime


class DocumentList(BaseModel):
    items: list[DocumentSummary]
    next_cursor: str | None


class DocumentTable(BaseModel):
    dataset_id: uuid.UUID
    name: str
    row_count: int
    source_locator: dict[str, Any]


class DocumentDetail(DocumentSummary):
    tables: list[DocumentTable]


class Chunk(BaseModel):
    ordinal: int
    block: int  # the block's row number in the text dataset
    part: int  # a long block is cut into parts
    page: int | None
    kind: str
    level: int | None
    text: str
    locator: str | None


class ChunkPage(BaseModel):
    chunks: list[Chunk]
    next_cursor: int | None


class SearchHit(BaseModel):
    document_id: uuid.UUID
    title: str | None
    file: str | None
    archive_member: str | None
    unit: Literal["page", "slide"] | None
    ordinal: int
    page: int | None
    kind: str
    locator: str | None
    snippet: str  # matched words between U+0002 and U+0003
    rank: float


class SearchResult(BaseModel):
    hits: list[SearchHit]
    next_offset: int | None


# --------------------------------------------------------------------------------------- helpers
_SUMMARY = (
    "d.id, d.dataset_id, d.batch_id, d.source_id, d.title, d.file, d.archive_member, d.unit, d.page_count, "
    "d.block_count, d.chunk_count, d.char_count, d.truncated, d.created_at"
)


def _summary(row: Any) -> dict[str, Any]:
    return {k: getattr(row, k) for k in DocumentSummary.model_fields}


def _encode_cursor(created_at: datetime, document_id: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(f"{created_at.isoformat()}|{document_id}".encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        stamp, _, ident = raw.partition("|")
        return datetime.fromisoformat(stamp), uuid.UUID(ident)
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise ProblemError(
            400, slug="bad-cursor", detail="The cursor is not one this API returned."
        ) from None


def _doc(value: Any) -> Any:
    """jsonb arrives as text through asyncpg without a codec."""
    return json.loads(value) if isinstance(value, str) else value


# ---------------------------------------------------------------------------------------- routes
@router.get("", response_model=DocumentList, summary="Documents of the active organisation, newest first")
async def list_documents(
    t: TenantDep,
    s: StateDep,
    batch_id: uuid.UUID | None = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> DocumentList:
    t.require(PERMISSION)
    where: list[str] = ["true"]
    params: dict[str, Any] = {"limit": limit + 1}
    if batch_id is not None:
        where.append("d.batch_id = :batch_id")
        params["batch_id"] = batch_id
    if cursor is not None:
        params["ts"], params["after_id"] = _decode_cursor(cursor)
        where.append("(d.created_at, d.id) < (:ts, :after_id)")
    sql = (
        f"SELECT {_SUMMARY} FROM documents.document d WHERE {' AND '.join(where)} "
        "ORDER BY d.created_at DESC, d.id DESC LIMIT :limit"
    )
    async with s.pools.connect(t.tenant) as conn:
        rows = (await conn.execute(text(sql), params)).all()
    more = len(rows) > limit
    rows = rows[:limit]
    following = _encode_cursor(rows[-1].created_at, rows[-1].id) if more else None
    return DocumentList(items=[DocumentSummary(**_summary(r)) for r in rows], next_cursor=following)


@router.get("/search", response_model=SearchResult, summary="Search the text of every document")
async def search_documents(
    t: TenantDep,
    s: StateDep,
    q: Annotated[str, Query(min_length=1, max_length=500, description="Words to find, as in a web search.")],
    document_id: Annotated[uuid.UUID | None, Query(description="Search one document only.")] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0, le=MAX_OFFSET)] = 0,
) -> SearchResult:
    t.require(PERMISSION)
    within = "AND c.document_id = :document_id" if document_id is not None else ""
    sql = f"""
        WITH q AS (SELECT websearch_to_tsquery('simple', :q) AS query),
        hits AS (
            SELECT c.document_id, c.ordinal, c.page, c.kind, c.locator, c.text, ts_rank_cd(c.tsv, q.query) AS rank
            FROM documents.chunk c, q
            WHERE c.tsv @@ q.query {within}
            ORDER BY rank DESC, c.document_id, c.ordinal
            LIMIT :limit OFFSET :offset
        )
        SELECT h.document_id, d.title, d.file, d.archive_member, d.unit, h.ordinal, h.page, h.kind, h.locator,
               h.rank, ts_headline('simple', h.text, q.query, :headline) AS snippet
        FROM hits h JOIN documents.document d ON d.id = h.document_id, q
        ORDER BY h.rank DESC, h.document_id, h.ordinal
    """
    params: dict[str, Any] = {"q": q, "limit": limit + 1, "offset": offset, "headline": HEADLINE}
    if document_id is not None:
        params["document_id"] = document_id
    async with s.pools.connect(t.tenant) as conn:
        rows = (await conn.execute(text(sql), params)).all()
    more = len(rows) > limit and offset + limit <= MAX_OFFSET
    hits = [
        SearchHit(
            document_id=r.document_id,
            title=r.title,
            file=r.file,
            archive_member=r.archive_member,
            unit=r.unit,
            ordinal=r.ordinal,
            page=r.page,
            kind=r.kind,
            locator=r.locator,
            snippet=r.snippet,
            rank=float(r.rank),
        )
        for r in rows[:limit]
    ]
    return SearchResult(hits=hits, next_offset=offset + limit if more else None)


@router.get(
    "/{document_id}", response_model=DocumentDetail, summary="One document and the tables found in it"
)
async def get_document(document_id: uuid.UUID, t: TenantDep, s: StateDep) -> DocumentDetail:
    t.require(PERMISSION)
    async with s.pools.connect(t.tenant) as conn:
        row = (
            await conn.execute(
                text(f"SELECT {_SUMMARY} FROM documents.document d WHERE d.id = :id"), {"id": document_id}
            )
        ).one_or_none()
        if row is None:
            raise not_found()
        # The document's tables: the parser's other datasets from the same file (and archive member), an image's
        # invoice or receipt fields included (ADR-0030).
        tables = (
            await conn.execute(
                text(
                    "SELECT t.id, t.name, t.row_count, t.source_locator FROM raw_registry.raw_dataset t "
                    "JOIN raw_registry.raw_dataset x ON x.id = :text_id "
                    "WHERE t.batch_id = x.batch_id AND t.id <> x.id "
                    "AND split_part(t.schema_snapshot ->> 'parser', '/', 1) IN ('documents', 'images') "
                    "AND coalesce(t.source_locator ->> 'content', 'fields') = 'fields' "
                    "AND t.source_locator ->> 'file' IS NOT DISTINCT FROM x.source_locator ->> 'file' "
                    "AND t.source_locator ->> 'archive_member' IS NOT DISTINCT FROM "
                    "x.source_locator ->> 'archive_member' ORDER BY t.stream"
                ),
                {"text_id": row.dataset_id},
            )
        ).all()
    return DocumentDetail(
        **_summary(row),
        tables=[
            DocumentTable(
                dataset_id=r.id,
                name=r.name,
                row_count=r.row_count,
                source_locator=_doc(r.source_locator) or {},
            )
            for r in tables
        ],
    )


@router.get("/{document_id}/chunks", response_model=ChunkPage, summary="A document's text in reading order")
async def get_chunks(
    document_id: uuid.UUID,
    t: TenantDep,
    s: StateDep,
    cursor: Annotated[int, Query(ge=0, description="Chunks after this ordinal; 0 starts at the top.")] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
) -> ChunkPage:
    t.require(PERMISSION)
    async with s.pools.connect(t.tenant) as conn:
        found = (
            await conn.execute(text("SELECT 1 FROM documents.document WHERE id = :id"), {"id": document_id})
        ).one_or_none()
        if found is None:
            raise not_found()
        rows = (
            await conn.execute(
                text(
                    "SELECT ordinal, block, part, page, kind, level, text, locator FROM documents.chunk "
                    "WHERE document_id = :id AND ordinal > :cursor ORDER BY ordinal LIMIT :limit"
                ),
                {"id": document_id, "cursor": cursor, "limit": limit + 1},
            )
        ).all()
    more = len(rows) > limit
    chunks = [Chunk(**r._asdict()) for r in rows[:limit]]
    return ChunkPage(chunks=chunks, next_cursor=chunks[-1].ordinal if more else None)
