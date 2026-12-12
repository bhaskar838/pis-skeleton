"""Phase 3 (P3-T2a, ADR-0085): the tool registry (SPEC §7.2, §11.1).

* ``tool``          one row per tool ID (``finance.revenue_by_month``): its name and category, from the newest version
  imported, ``latest_version`` (the newest published one, set when a version is published: P3-T2b) and a status.
* ``tool_version``  one row per version imported by image digest: the image's repository and digest, the tool's
  manifest as the image carries it (``/dcs/manifest.json``), its ERI version, facts about the image (platform, user,
  entrypoint, environment variable names, layers, size; never environment values) and a status: ``imported``, then
  ``published`` or ``rejected`` (P3-T2b: signature and contract test), and ``retired``. A version is immutable: one
  digest per (tool, version) and one (tool, version) per digest.

Platform tables like the control panel's: every scope may read them (the marketplace shows tools to organisations);
only platform scope writes. The app role may insert and update, never delete: a version that was imported stays on
record, retired at most.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-12
"""

from __future__ import annotations

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

PLATFORM = "current_setting('app.scope', true) = 'platform'"
TOOL_ID = r"^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31}){1,3}$"
DIGEST = r"^sha256:[0-9a-f]{64}$"


def _platform_writes(table: str) -> str:
    return (
        f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;\n"
        f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;\n"
        f"CREATE POLICY {table}_read ON {table} FOR SELECT USING (true);\n"
        f"CREATE POLICY {table}_insert ON {table} FOR INSERT WITH CHECK ({PLATFORM});\n"
        f"CREATE POLICY {table}_update ON {table} FOR UPDATE USING ({PLATFORM}) WITH CHECK ({PLATFORM});\n"
    )


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE tool (
            id              text PRIMARY KEY CHECK (id ~ '{TOOL_ID}'),
            name            text NOT NULL CHECK (length(name) BETWEEN 1 AND 80),
            category        text NOT NULL CHECK (length(category) BETWEEN 1 AND 100),
            latest_version  text CHECK (length(latest_version) <= 32),
            status          text NOT NULL DEFAULT 'active' CHECK (status IN ('active','retired')),
            created_at      timestamptz NOT NULL DEFAULT now(),
            updated_at      timestamptz
        );

        CREATE TABLE tool_version (
            id              uuid PRIMARY KEY,
            tool_id         text NOT NULL REFERENCES tool(id),
            version         text NOT NULL CHECK (length(version) BETWEEN 5 AND 32),
            major           integer NOT NULL CHECK (major >= 0),
            minor           integer NOT NULL CHECK (minor >= 0),
            patch           integer NOT NULL CHECK (patch >= 0),
            prerelease      text CHECK (length(prerelease) <= 32),
            repository      text NOT NULL CHECK (length(repository) BETWEEN 1 AND 255),
            image_digest    text NOT NULL UNIQUE CHECK (image_digest ~ '{DIGEST}'),
            manifest        jsonb NOT NULL CHECK (jsonb_typeof(manifest) = 'object'
                                                  AND pg_column_size(manifest) <= 262144),
            eri_version     text NOT NULL CHECK (eri_version ~ '^[0-9]+\\.[0-9]+$'),
            image           jsonb NOT NULL CHECK (jsonb_typeof(image) = 'object'),
            contract_test   jsonb,
            status          text NOT NULL DEFAULT 'imported'
                            CHECK (status IN ('imported','published','rejected','retired')),
            imported_by     text NOT NULL CHECK (length(imported_by) BETWEEN 1 AND 320),
            imported_at     timestamptz NOT NULL DEFAULT now(),
            published_at    timestamptz,
            retired_at      timestamptz,
            UNIQUE (tool_id, version)
        );
        CREATE INDEX tool_version_tool_idx ON tool_version (tool_id, major DESC, minor DESC, patch DESC);

        {_platform_writes("tool")}
        {_platform_writes("tool_version")}
        GRANT SELECT, INSERT, UPDATE ON tool, tool_version TO dcs_control_app;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS tool_version; DROP TABLE IF EXISTS tool;")
