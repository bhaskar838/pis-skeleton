"""Documents store (SPEC §5.7 "free text → `documents` store (searchable, not mapped)", §11.2; P1-T7e, ADR-0029).

* ``document``  one row per document read by the ``documents`` parser: its ``text`` dataset, the file (and archive
  member) it came from, a title, and counts.
* ``chunk``     the document's text in reading order: one row per text block, or per part of a long block, with
  the block's page or slide, kind, level and row locator. ``tsv`` is the full-text vector, built by Postgres with
  the ``simple`` configuration (lower-cased words, no stemming, no stop words), so every language and script is
  indexed the same way.

Both are derived from Bronze (the ``text`` dataset) and can be rebuilt from it; the worker role may write and
remove them. Embeddings (SPEC: "text + pgvector embedding") come with the embedding model in Phase 2.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-05
"""

from __future__ import annotations

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE documents.document (
            id              uuid PRIMARY KEY,
            dataset_id      uuid NOT NULL UNIQUE REFERENCES raw_registry.raw_dataset (id),
            batch_id        uuid NOT NULL REFERENCES raw_registry.ingestion_batch (id),
            source_id       text NOT NULL,
            file            text,
            archive_member  text,
            title           text,
            unit            text CHECK (unit IN ('page', 'slide')),
            page_count      integer CHECK (page_count >= 0),
            block_count     integer NOT NULL DEFAULT 0 CHECK (block_count >= 0),
            chunk_count     integer NOT NULL DEFAULT 0 CHECK (chunk_count >= 0),
            char_count      bigint NOT NULL DEFAULT 0 CHECK (char_count >= 0),
            truncated       boolean NOT NULL DEFAULT false,
            indexer_version text NOT NULL,
            created_at      timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX document_created_idx ON documents.document (created_at DESC, id DESC)")
    op.execute("CREATE INDEX document_batch_idx ON documents.document (batch_id)")
    op.execute(
        """
        CREATE TABLE documents.chunk (
            document_id uuid NOT NULL REFERENCES documents.document (id) ON DELETE CASCADE,
            ordinal     integer NOT NULL CHECK (ordinal >= 1),
            block       bigint NOT NULL CHECK (block >= 1),
            part        integer NOT NULL DEFAULT 1 CHECK (part >= 1),
            page        integer,
            kind        text NOT NULL,
            level       integer,
            text        text NOT NULL,
            locator     text,
            tsv         tsvector GENERATED ALWAYS AS (to_tsvector('simple'::regconfig, text)) STORED,
            PRIMARY KEY (document_id, ordinal)
        )
        """
    )
    op.execute("CREATE INDEX chunk_tsv_idx ON documents.chunk USING gin (tsv)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS documents.chunk")
    op.execute("DROP TABLE IF EXISTS documents.document")
