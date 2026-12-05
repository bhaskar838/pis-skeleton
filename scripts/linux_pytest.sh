#!/usr/bin/env bash
# Runs pytest in a Linux container that has the parse sandbox's system tools (mdbtools for MS Access, bsdtar for 7z
# and RAR), for tests that skip on a developer machine without them. Arguments go to pytest.
# Example: scripts/linux_pytest.sh services/parse_worker/tests/test_access.py -q
# The repository is mounted read-write (so DCS_UPDATE_GOLDEN=1 can refresh snapshots); the virtualenv and uv's cache
# live in Docker volumes, never in the working tree.
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
MSYS_NO_PATHCONV=1 docker run --rm \
  -v "$root:/work" -w /work \
  -v dcs-linux-venv:/venv -v dcs-uv-cache:/root/.cache/uv \
  -e UV_PROJECT_ENVIRONMENT=/venv -e UV_LINK_MODE=copy -e DCS_UPDATE_GOLDEN="${DCS_UPDATE_GOLDEN:-}" \
  ghcr.io/astral-sh/uv:python3.12-bookworm-slim bash -c '
    set -euo pipefail
    apt-get update -qq >/dev/null
    apt-get install -y -qq --no-install-recommends mdbtools libarchive-tools >/dev/null
    uv sync --frozen --quiet
    uv run --frozen --no-sync pytest -p no:cacheprovider "$@"' pytest "$@"
