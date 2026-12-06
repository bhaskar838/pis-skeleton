# The SQL Server restore image (P1-T5b, ADR-0035): the parse sandbox server with the SQL Server parser only, on
# Microsoft's SQL Server 2025 image (Ubuntu 24.04, its Python 3.12 and ODBC Driver 18), plus SqlPackage for .bacpac
# files. SQL Server runs as Express (MSSQL_PID=Express, set by restore_runner.mssql): free, production use allowed
# (plan D5); running this image accepts Microsoft's SQL Server Express and SqlPackage licence terms. Each backup is
# restored into a throw-away server inside its job; the image runs only the `restore-mssql-sandbox` service, under
# the same isolation as parse-sandbox (no network, uid 10001, read-only root, no capabilities), one job per
# container start (DCS_SANDBOX_ONE_JOB): nothing a backup started outlives its job.

ARG MSSQL_IMAGE=mcr.microsoft.com/mssql/server:2025-latest

FROM ${MSSQL_IMAGE} AS build
USER root
COPY --from=ghcr.io/astral-sh/uv:python3.12-bookworm-slim /usr/local/bin/uv /usr/local/bin/uv
# The image's own Python 3.12: the runtime stage has the same one, so the virtualenv's interpreter link holds.
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PYTHON=/usr/bin/python3.12
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY packages/py/dcs_common/pyproject.toml packages/py/dcs_common/pyproject.toml
COPY packages/py/dcs_authz/pyproject.toml packages/py/dcs_authz/pyproject.toml
COPY packages/py/dcs_vault/pyproject.toml packages/py/dcs_vault/pyproject.toml
COPY packages/py/dcs_cbm/pyproject.toml packages/py/dcs_cbm/pyproject.toml
COPY packages/py/dcs_contracts/pyproject.toml packages/py/dcs_contracts/pyproject.toml
COPY services/control_api/pyproject.toml services/control_api/pyproject.toml
COPY services/data_api/pyproject.toml services/data_api/pyproject.toml
COPY services/realtime_gw/pyproject.toml services/realtime_gw/pyproject.toml
COPY services/parse_worker/pyproject.toml services/parse_worker/pyproject.toml
COPY services/parse_sandbox/pyproject.toml services/parse_sandbox/pyproject.toml
COPY services/parse_docs/pyproject.toml services/parse_docs/pyproject.toml
COPY services/restore_runner/pyproject.toml services/restore_runner/pyproject.toml
COPY services/mail_in/pyproject.toml services/mail_in/pyproject.toml
COPY services/sftp_gateway/pyproject.toml services/sftp_gateway/pyproject.toml
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --package dcs-restore-runner --no-install-workspace
COPY packages/py packages/py
COPY services/control_api services/control_api
COPY services/parse_worker services/parse_worker
COPY services/parse_sandbox services/parse_sandbox
COPY services/restore_runner services/restore_runner
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package dcs-restore-runner

FROM ${MSSQL_IMAGE} AS runtime
USER root
# SqlPackage 170.6.60 (self-contained, .NET 10), pinned by URL and checksum; fetched with the image's Python, which
# has no curl or unzip. ICU and libunwind are already in the image.
ARG SQLPACKAGE_URL=https://download.microsoft.com/download/79947157-18ea-4d8e-88af-c0906e8ee413/sqlpackage-linux-x64-en-170.6.60.2.zip
ARG SQLPACKAGE_SHA256=ed92cfc69be63bcdfb9079c6e73cfcfe7707e67630e3cc5834cf8fdd6f42da7c
RUN python3 -c "import hashlib, sys, urllib.request, zipfile; \
url, sha = sys.argv[1:3]; urllib.request.urlretrieve(url, '/tmp/sqlpackage.zip'); \
digest = hashlib.sha256(open('/tmp/sqlpackage.zip', 'rb').read()).hexdigest(); \
digest == sha or sys.exit('SqlPackage checksum mismatch'); \
zipfile.ZipFile('/tmp/sqlpackage.zip').extractall('/opt/sqlpackage')" "$SQLPACKAGE_URL" "$SQLPACKAGE_SHA256" \
 && rm /tmp/sqlpackage.zip && chmod -R a+rX /opt/sqlpackage && chmod 0755 /opt/sqlpackage/sqlpackage
# sqlservr carries the file capability cap_net_bind_service; with every capability dropped (cap_drop: ALL) the kernel
# refuses to run a binary whose file capabilities it cannot grant. Port 1433 needs none, so it is removed.
RUN python3 -c "import os; os.removexattr('/opt/mssql/bin/sqlservr', 'security.capability')" \
 && mkdir -p /scratch /run/dcs-parse \
 && chown 10001:10001 /scratch /run/dcs-parse && chmod 0700 /scratch && chmod 0770 /run/dcs-parse
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    DCS_SANDBOX_REGISTRY=restore_runner.mssql_registry:registry \
    DCS_SANDBOX_ONE_JOB=true
# uid 10001 is the image's own `mssql` user, the same uid every sandbox runs as.
USER 10001
ENTRYPOINT []
CMD ["python", "-m", "parse_sandbox"]
