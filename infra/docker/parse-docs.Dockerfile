# The parse-docs image (plan D3, ADR-0028): the parse sandbox server with the document parsers only, Docling and its
# models, Tesseract (eng + hin) and LibreOffice (legacy .doc, .rtf and .ppt, which Docling converts first). About
# 3 GB, so it is separate from dcs-pis/python and runs only the `parse-docs` sandbox (compose profile `heavy`).
# The container runs with the same isolation as parse-sandbox: no network, uid 10001, read-only root.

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
# Third-party layer first (PyTorch CPU, Docling: cached unless the lockfile changes), then the models.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --package dcs-parse-docs --extra docling --no-install-workspace
# Layout model (Heron) and TableFormer, fetched at build time: the sandbox has no network.
RUN /app/.venv/bin/docling-tools models download layout tableformer -o /opt/docling-models \
 && rm -rf /opt/docling-models/*-onnx
COPY packages/py packages/py
COPY services/control_api services/control_api
COPY services/data_api services/data_api
COPY services/realtime_gw services/realtime_gw
COPY services/parse_worker services/parse_worker
COPY services/parse_sandbox services/parse_sandbox
COPY services/parse_docs services/parse_docs
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package dcs-parse-docs --extra docling

FROM python:3.12-slim-bookworm AS runtime
# Tesseract (Apache-2.0) with English and Hindi; LibreOffice Writer and Impress without a GUI (MPL-2.0), run by
# Docling as separate processes; DejaVu fonts for LibreOffice's rendering.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      tesseract-ocr tesseract-ocr-eng tesseract-ocr-hin \
      libreoffice-writer-nogui libreoffice-impress-nogui fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*
RUN groupadd --system dcs && useradd --system --gid dcs --home /app dcs \
 && groupadd --gid 10001 parsebox \
 && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin parsebox \
 && mkdir -p /scratch /run/dcs-parse \
 && chown 10001:10001 /scratch /run/dcs-parse && chmod 0700 /scratch && chmod 0770 /run/dcs-parse
WORKDIR /app
COPY --from=build --chown=dcs:dcs /app/.venv /app/.venv
COPY --from=build /opt/docling-models /opt/docling-models
# The sandbox passes the job process only the variables named in DCS_SANDBOX_JOB_ENV (besides PATH and locale).
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 DCS_DOCLING_MODELS=/opt/docling-models \
    OMP_NUM_THREADS=2 DCS_DOCS_THREADS=2 \
    DCS_SANDBOX_REGISTRY=parse_docs.registry:registry \
    DCS_SANDBOX_JOB_ENV=HF_HUB_OFFLINE,TRANSFORMERS_OFFLINE,DCS_DOCLING_MODELS,OMP_NUM_THREADS,DCS_DOCS_THREADS
USER parsebox
CMD ["python", "-m", "parse_sandbox"]
