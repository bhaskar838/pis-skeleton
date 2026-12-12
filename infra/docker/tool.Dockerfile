# The base image of every Intelligence Engine tool (SPEC §7.5, §7.8; plan D12; ADR-0083): Python 3.12 with the Tool
# SDK, the contracts, SQLAlchemy and psycopg 3, and nothing else of the exoskeleton. A tool image adds its code and
# its manifest (engine/reference_tools/ builds the reference tools this way):
#
#   FROM dcs-pis/tool-base:<version>
#   COPY manifest.json /dcs/manifest.json
#   COPY ref_echo /opt/tool/ref_echo
#   CMD ["ref_echo.main"]
#
# (or ENV DCS_TOOL_MODULE=<module>, which a build argument can set). The entrypoint imports that module, runs its
# @run handler and exits with the ERI's code (0, 10, 20 or 1). The sandbox runs the image as uid 10001 on a read-only
# root, with /dcs/in (read-only), /dcs/out and /dcs/models mounted and no network but the tenant database (plan D5).

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS build
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY packages/py/dcs_contracts/pyproject.toml packages/py/dcs_contracts/pyproject.toml
COPY packages/py/dcs_tool_sdk/pyproject.toml packages/py/dcs_tool_sdk/pyproject.toml
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --package dcs-tool-sdk --no-install-workspace
COPY packages/py/dcs_contracts packages/py/dcs_contracts
COPY packages/py/dcs_tool_sdk packages/py/dcs_tool_sdk
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package dcs-tool-sdk

FROM python:3.12-slim-bookworm AS tool-base
LABEL org.opencontainers.image.title="dcs-pis tool base" \
      org.opencontainers.image.description="Base image for Intelligence Engine tools: the DCS-PIS Tool SDK (ERI v1)"
RUN groupadd --gid 10001 tool \
 && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin tool \
 && mkdir -p /dcs/in /dcs/out /dcs/models /opt/tool
COPY --from=build /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/opt/tool
WORKDIR /opt/tool
USER 10001:10001
ENTRYPOINT ["python", "-m", "dcs_tool_sdk"]
