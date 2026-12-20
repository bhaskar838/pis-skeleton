"""Phase 4 (P4-T5b, ADR-0122): the OAuth broker — sign-in states, and the app secrets the acquire worker opens.

* ``oauth_state``      one sign-in at a vendor: the organisation, person, source and provider it is bound to, the PKCE
  verifier sealed to the acquire worker's transit key (control-api cannot open it), the callback address the vendor
  was given, when it expires and when it was used. RLS scopes rows to the organisation; control-api marks a state
  used once, in the transaction that reads it, and deletes an organisation's expired ones.
* ``platform_secret``  the acquire worker exchanges codes and refreshes tokens with each provider's app secret (plan
  D3), so ``dcs_control_acquire`` reads the panel's sealed OAuth client secrets, and no other: a restrictive policy
  on top of the table's platform-only one. It opens them with the platform key, as the control panel does.

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-20
"""

from __future__ import annotations

from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

PLATFORM = "current_setting('app.scope', true) = 'platform'"
ORG = "nullif(current_setting('app.org_id', true), '')::uuid"
OAUTH_APP_SECRET = r"key ~ '^electricals\.oauth_[a-z][a-z0-9_]*_client_secret$'"  # noqa: S105 - a key pattern


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE oauth_state (
            id            uuid PRIMARY KEY,
            org_id        uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
            user_id       uuid NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
            source_id     uuid NOT NULL REFERENCES source(id) ON DELETE CASCADE,
            provider      text NOT NULL CHECK (provider ~ '^[a-z][a-z0-9_]{{1,47}}$'),
            verifier_box  text CHECK (length(verifier_box) <= 4096),
            redirect_uri  text NOT NULL CHECK (length(redirect_uri) <= 2048),
            expires_at    timestamptz NOT NULL,
            used_at       timestamptz,
            created_at    timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX oauth_state_org_expires_idx ON oauth_state (org_id, expires_at);
        ALTER TABLE oauth_state ENABLE ROW LEVEL SECURITY;
        ALTER TABLE oauth_state FORCE ROW LEVEL SECURITY;
        CREATE POLICY oauth_state_scope ON oauth_state
            USING ({PLATFORM} OR org_id = {ORG}) WITH CHECK ({PLATFORM} OR org_id = {ORG});
        GRANT SELECT, INSERT, DELETE ON oauth_state TO dcs_control_app;
        GRANT UPDATE (used_at) ON oauth_state TO dcs_control_app;

        GRANT SELECT ON platform_secret TO dcs_control_acquire;
        CREATE POLICY platform_secret_acquire ON platform_secret AS RESTRICTIVE FOR SELECT TO dcs_control_acquire
            USING ({OAUTH_APP_SECRET});
        """
    )


def downgrade() -> None:
    op.execute(
        """
        SELECT set_config('app.scope', 'platform', true);  -- the tables' forced RLS applies to their owner too
        DROP POLICY IF EXISTS platform_secret_acquire ON platform_secret;
        REVOKE ALL ON platform_secret FROM dcs_control_acquire;
        DROP TABLE IF EXISTS oauth_state;
        """
    )
