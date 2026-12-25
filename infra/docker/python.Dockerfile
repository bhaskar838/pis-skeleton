# One image for every Python service (control-api, control-worker, data-api, realtime-gw, migrations, parse-worker,
# parse-docs-worker, restore-worker, parse-sandbox, transform-worker, acquire-worker). The parse-docs and restore
# sandboxes have their own images (parse-docs.Dockerfile, ADR-0028; restore.Dockerfile, ADR-0034). The acquire
# worker's connectors are workspace packages too: each names its class under the `dcs.connectors` entry points.
# The compose `command` selects the process. Non-root, no dev dependencies.
# Target `mapping` is the same image plus the mapping worker's embedding model (ADR-0060), target `acquire` the same plus
# Microsoft's ODBC driver, which the SQL Server connector reads through (ADR-0186); the default target, the last stage,
# has neither.

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS build
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
# Dependency layer first (cached unless the lockfile or pyprojects change)
COPY pyproject.toml uv.lock ./
COPY packages/py/dcs_common/pyproject.toml packages/py/dcs_common/pyproject.toml
COPY packages/py/dcs_authz/pyproject.toml packages/py/dcs_authz/pyproject.toml
COPY packages/py/dcs_vault/pyproject.toml packages/py/dcs_vault/pyproject.toml
COPY packages/py/dcs_cbm/pyproject.toml packages/py/dcs_cbm/pyproject.toml
COPY packages/py/dcs_dsl/pyproject.toml packages/py/dcs_dsl/pyproject.toml
COPY packages/py/dcs_transform/pyproject.toml packages/py/dcs_transform/pyproject.toml
COPY packages/py/dcs_model_gateway/pyproject.toml packages/py/dcs_model_gateway/pyproject.toml
COPY packages/py/dcs_contracts/pyproject.toml packages/py/dcs_contracts/pyproject.toml
COPY packages/py/dcs_tool_sdk/pyproject.toml packages/py/dcs_tool_sdk/pyproject.toml
COPY packages/py/dcs_connector_sdk/pyproject.toml packages/py/dcs_connector_sdk/pyproject.toml
COPY services/control_api/pyproject.toml services/control_api/pyproject.toml
COPY services/data_api/pyproject.toml services/data_api/pyproject.toml
COPY services/realtime_gw/pyproject.toml services/realtime_gw/pyproject.toml
COPY services/parse_worker/pyproject.toml services/parse_worker/pyproject.toml
COPY services/parse_sandbox/pyproject.toml services/parse_sandbox/pyproject.toml
COPY services/parse_docs/pyproject.toml services/parse_docs/pyproject.toml
COPY services/restore_runner/pyproject.toml services/restore_runner/pyproject.toml
COPY services/mail_in/pyproject.toml services/mail_in/pyproject.toml
COPY services/sftp_gateway/pyproject.toml services/sftp_gateway/pyproject.toml
COPY services/transform_worker/pyproject.toml services/transform_worker/pyproject.toml
COPY services/mapping_worker/pyproject.toml services/mapping_worker/pyproject.toml
COPY services/sandbox_launcher/pyproject.toml services/sandbox_launcher/pyproject.toml
COPY services/tool_runner/pyproject.toml services/tool_runner/pyproject.toml
COPY services/acquire_worker/pyproject.toml services/acquire_worker/pyproject.toml
COPY connectors/razorpay/pyproject.toml connectors/razorpay/pyproject.toml
COPY connectors/hubspot/pyproject.toml connectors/hubspot/pyproject.toml
COPY connectors/zoho_crm/pyproject.toml connectors/zoho_crm/pyproject.toml
COPY connectors/pipedrive/pyproject.toml connectors/pipedrive/pyproject.toml
COPY connectors/salesforce/pyproject.toml connectors/salesforce/pyproject.toml
COPY connectors/freshsales/pyproject.toml connectors/freshsales/pyproject.toml
COPY connectors/leadsquared/pyproject.toml connectors/leadsquared/pyproject.toml
COPY connectors/quickbooks_online/pyproject.toml connectors/quickbooks_online/pyproject.toml
COPY connectors/xero/pyproject.toml connectors/xero/pyproject.toml
COPY connectors/zoho_books/pyproject.toml connectors/zoho_books/pyproject.toml
COPY connectors/odoo/pyproject.toml connectors/odoo/pyproject.toml
COPY connectors/stripe/pyproject.toml connectors/stripe/pyproject.toml
COPY connectors/paypal/pyproject.toml connectors/paypal/pyproject.toml
COPY connectors/shopify/pyproject.toml connectors/shopify/pyproject.toml
COPY connectors/woocommerce/pyproject.toml connectors/woocommerce/pyproject.toml
COPY connectors/amazon_seller/pyproject.toml connectors/amazon_seller/pyproject.toml
COPY connectors/google_ads/pyproject.toml connectors/google_ads/pyproject.toml
COPY connectors/meta_ads/pyproject.toml connectors/meta_ads/pyproject.toml
COPY connectors/linkedin_ads/pyproject.toml connectors/linkedin_ads/pyproject.toml
COPY connectors/google_analytics_4/pyproject.toml connectors/google_analytics_4/pyproject.toml
COPY connectors/google_search_console/pyproject.toml connectors/google_search_console/pyproject.toml
COPY connectors/mailchimp/pyproject.toml connectors/mailchimp/pyproject.toml
COPY connectors/klaviyo/pyproject.toml connectors/klaviyo/pyproject.toml
COPY connectors/freshdesk/pyproject.toml connectors/freshdesk/pyproject.toml
COPY connectors/zendesk/pyproject.toml connectors/zendesk/pyproject.toml
COPY connectors/google_drive/pyproject.toml connectors/google_drive/pyproject.toml
COPY connectors/onedrive/pyproject.toml connectors/onedrive/pyproject.toml
COPY connectors/dropbox/pyproject.toml connectors/dropbox/pyproject.toml
COPY connectors/postgres/pyproject.toml connectors/postgres/pyproject.toml
COPY connectors/mysql/pyproject.toml connectors/mysql/pyproject.toml
COPY connectors/mariadb/pyproject.toml connectors/mariadb/pyproject.toml
COPY connectors/mongodb/pyproject.toml connectors/mongodb/pyproject.toml
COPY connectors/bigquery/pyproject.toml connectors/bigquery/pyproject.toml
COPY connectors/snowflake/pyproject.toml connectors/snowflake/pyproject.toml
COPY connectors/oracle/pyproject.toml connectors/oracle/pyproject.toml
COPY connectors/mssql/pyproject.toml connectors/mssql/pyproject.toml
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-workspace
COPY packages/py packages/py
COPY services/control_api services/control_api
COPY services/data_api services/data_api
COPY services/realtime_gw services/realtime_gw
COPY services/parse_worker services/parse_worker
COPY services/parse_sandbox services/parse_sandbox
# Without its `docling` extra: the routing half and pdfplumber only. Docling lives in parse-docs.Dockerfile.
COPY services/parse_docs services/parse_docs
# Pure Python: PostgreSQL and MariaDB are only in restore.Dockerfile (ADR-0034).
COPY services/restore_runner services/restore_runner
COPY services/mail_in services/mail_in
COPY services/sftp_gateway services/sftp_gateway
COPY services/transform_worker services/transform_worker
COPY services/mapping_worker services/mapping_worker
COPY services/sandbox_launcher services/sandbox_launcher
COPY services/tool_runner services/tool_runner
COPY services/acquire_worker services/acquire_worker
# A connector's package only: its cassettes and tests stay out of the image.
COPY connectors/razorpay/src connectors/razorpay/src
COPY connectors/hubspot/src connectors/hubspot/src
COPY connectors/zoho_crm/src connectors/zoho_crm/src
COPY connectors/pipedrive/src connectors/pipedrive/src
COPY connectors/salesforce/src connectors/salesforce/src
COPY connectors/freshsales/src connectors/freshsales/src
COPY connectors/leadsquared/src connectors/leadsquared/src
COPY connectors/quickbooks_online/src connectors/quickbooks_online/src
COPY connectors/xero/src connectors/xero/src
COPY connectors/zoho_books/src connectors/zoho_books/src
COPY connectors/odoo/src connectors/odoo/src
COPY connectors/stripe/src connectors/stripe/src
COPY connectors/paypal/src connectors/paypal/src
COPY connectors/shopify/src connectors/shopify/src
COPY connectors/woocommerce/src connectors/woocommerce/src
COPY connectors/amazon_seller/src connectors/amazon_seller/src
COPY connectors/google_ads/src connectors/google_ads/src
COPY connectors/meta_ads/src connectors/meta_ads/src
COPY connectors/linkedin_ads/src connectors/linkedin_ads/src
COPY connectors/google_analytics_4/src connectors/google_analytics_4/src
COPY connectors/google_search_console/src connectors/google_search_console/src
COPY connectors/mailchimp/src connectors/mailchimp/src
COPY connectors/klaviyo/src connectors/klaviyo/src
COPY connectors/freshdesk/src connectors/freshdesk/src
COPY connectors/zendesk/src connectors/zendesk/src
COPY connectors/google_drive/src connectors/google_drive/src
COPY connectors/onedrive/src connectors/onedrive/src
COPY connectors/dropbox/src connectors/dropbox/src
COPY connectors/postgres/src connectors/postgres/src
COPY connectors/mysql/src connectors/mysql/src
COPY connectors/mariadb/src connectors/mariadb/src
COPY connectors/mongodb/src connectors/mongodb/src
COPY connectors/bigquery/src connectors/bigquery/src
COPY connectors/snowflake/src connectors/snowflake/src
COPY connectors/oracle/src connectors/oracle/src
COPY connectors/mssql/src connectors/mssql/src
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-editable

# The embedding model, pinned to one revision and checked file by file against its SHA-256 (mapping_worker.embeddings)
FROM build AS model
RUN /app/.venv/bin/python -m mapping_worker.embeddings /opt/dcs/models/bge-small-en-v1.5

FROM python:3.12-slim-bookworm AS service
# bsdtar (libarchive, BSD-2-Clause) reads 7z and RAR archives inside the parse sandbox (ADR-0024). mdbtools reads MS
# Access databases (ADR-0025): its programs are GPL and its library LGPL; the sandbox only runs the programs
# (mdb-tables, mdb-schema, mdb-export) as separate processes and links nothing against them. pst-utils (libpst, GPL)
# gives readpst, which turns Outlook .pst/.ost files into mailboxes and vCards (ADR-0032); run the same way.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libarchive-tools mdbtools pst-utils \
 && rm -rf /var/lib/apt/lists/*
# parse-sandbox runs as uid/gid 10001 (plan D2). /scratch and /run/dcs-parse are its volumes: new named volumes take
# these owners and modes. parse-worker joins group 10001 (compose group_add) to reach the socket; /var/lib/dcs/work
# is its working disk (expanded archives, ADR-0024). /var/lib/dcs/sftp holds the SFTP gateway's host key (ADR-0037).
# /run/dcs-launcher holds the sandbox launcher's socket (ADR-0086): root's, and group 10001's, whom the tool runner joins.
RUN groupadd --system dcs && useradd --system --gid dcs --home /app dcs \
 && groupadd --gid 10001 parsebox \
 && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin parsebox \
 && mkdir -p /var/lib/dcs/keys /var/lib/dcs/work /var/lib/dcs/sftp /scratch /run/dcs-parse /run/dcs-launcher \
 && chown dcs:dcs /var/lib/dcs/keys /var/lib/dcs/work /var/lib/dcs/sftp \
 && chmod 0700 /var/lib/dcs/work /var/lib/dcs/sftp \
 && chown 10001:10001 /scratch /run/dcs-parse && chmod 0700 /scratch && chmod 0770 /run/dcs-parse \
 && chown 0:10001 /run/dcs-launcher && chmod 0750 /run/dcs-launcher
WORKDIR /app
COPY --from=build --chown=dcs:dcs /app/.venv /app/.venv
# The release's connector catalog (ADR-0128): control-migrate loads it at every deploy (DCS_CATALOG_DIR).
COPY --chown=dcs:dcs catalog/schema.json /app/catalog/schema.json
COPY --chown=dcs:dcs catalog/seed /app/catalog/seed
ENV DCS_CATALOG_DIR=/app/catalog
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER dcs
EXPOSE 8000
CMD ["uvicorn", "control_api.main:build", "--factory", "--host", "0.0.0.0", "--port", "8000"]

# The mapping worker: it embeds dataset headers on the CPU and never downloads anything at run time.
FROM service AS mapping
COPY --from=model --chown=dcs:dcs /opt/dcs/models /opt/dcs/models
ENV DCS_EMBEDDING_MODEL_DIR=/opt/dcs/models/bge-small-en-v1.5
CMD ["python", "-m", "mapping_worker.worker"]

# The acquire worker: Microsoft's ODBC Driver 18 for SQL Server, from Microsoft's signed repository. Building it accepts
# the driver's licence terms for DCS (P5-Q16); the image is for DCS's own servers, never handed on.
FROM service AS acquire
USER root
COPY scripts/install_msodbcsql.sh infra/docker/microsoft.asc /tmp/
RUN bash /tmp/install_msodbcsql.sh /tmp/microsoft.asc \
 && rm -rf /var/lib/apt/lists/* /tmp/install_msodbcsql.sh /tmp/microsoft.asc
USER dcs
CMD ["python", "-m", "acquire_worker.worker"]

# Every other Python service (the default target)
FROM service AS runtime
