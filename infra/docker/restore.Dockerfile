# The restore image (P1-T5a, ADR-0034): the parse sandbox server with the restore parser only, plus PostgreSQL 18
# (PGDG; PostgreSQL License) and MariaDB 11.8 (Debian trixie; GPL-2.0, run as separate processes, nothing linked).
# Each SQL dump is restored into a throw-away server inside its job; the image runs only the `restore-sandbox`
# service, under the same isolation as parse-sandbox (no network, uid 10001, read-only root, no capabilities), one
# job per container start (DCS_SANDBOX_ONE_JOB): nothing a dump started outlives its job.

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS build
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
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

FROM python:3.12-slim-trixie AS runtime
# PostgreSQL from the PGDG repository (its signing key ships with postgresql-common), without the "main" cluster
# Debian creates on install; MariaDB from trixie, whose 11.8 reads MySQL 8's utf8mb4_0900 collations. The packages'
# own data directories are removed: every restore makes its own in the job directory.
RUN apt-get update \
 && apt-get install -y --no-install-recommends postgresql-common ca-certificates curl gnupg \
 && mkdir -p /etc/postgresql-common/createcluster.d \
 && echo "create_main_cluster = false" > /etc/postgresql-common/createcluster.d/no-main-cluster.conf \
 && /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y \
 && apt-get install -y --no-install-recommends postgresql-18 postgresql-client-18 mariadb-server mariadb-client \
 && apt-get purge -y curl gnupg && apt-get autoremove -y \
 && rm -rf /var/lib/apt/lists/* /var/lib/mysql /var/lib/postgresql/18/main
RUN groupadd --gid 10001 parsebox \
 && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin parsebox \
 && mkdir -p /scratch /run/dcs-parse \
 && chown 10001:10001 /scratch /run/dcs-parse && chmod 0700 /scratch && chmod 0770 /run/dcs-parse
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    DCS_SANDBOX_REGISTRY=restore_runner.registry:registry \
    DCS_SANDBOX_ONE_JOB=true
USER parsebox
CMD ["python", "-m", "parse_sandbox"]
