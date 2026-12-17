#!/usr/bin/env bash
# Builds the tool base image and every reference tool, pushes them to the dev registry (compose's `registry`,
# 127.0.0.1:5000), signs each as `cosign sign --key` does with the dev key (ADR-0110) and prints what M-09 imports for
# each (POST /v1/admin/registry/tools, ADR-0085): one JSON line with the repository and the digest. A tag only names
# the push; the import is by digest.
#
#   scripts/push_tools.sh [registry host:port] [tool folder ...]
#
# Each tool folder (tests/e2e/tools/showcase, the E2E journey's fixture) holds a manifest.json and a Dockerfile
# built from the repository's root on the same base; it is pushed and signed after the reference tools.
#
# The private key: DCS_TOOL_SIGNING_PRIVATE_KEY, else .env's (`make env` makes the pair). DCS_PYTHON: the Python
# that signs (default `uv run --no-sync python`).
set -euo pipefail
registry=${1:-localhost:5000}
shift || true
cd "$(dirname "$0")/.."
if [ -z "${DCS_TOOL_SIGNING_PRIVATE_KEY:-}" ] && [ -f .env ]; then
  DCS_TOOL_SIGNING_PRIVATE_KEY=$(sed -n 's/^DCS_TOOL_SIGNING_PRIVATE_KEY=//p' .env)
fi
[ -n "${DCS_TOOL_SIGNING_PRIVATE_KEY:-}" ] || { echo "no tool signing key: run make env (ADR-0110)" >&2; exit 1; }
export DCS_TOOL_SIGNING_PRIVATE_KEY
if [ -n "${DCS_PYTHON:-}" ]; then sign=("$DCS_PYTHON"); else sign=(uv run --no-sync python); fi
docker build -q -f infra/docker/tool.Dockerfile -t dcs-pis/tool-base:local . >/dev/null
for manifest in engine/reference_tools/src/ref_tools/manifests/ref.*.json; do
  id=$(basename "$manifest" .json)
  version=$(sed -n 's/^  "version": "\([^"]*\)",*$/\1/p' "$manifest")
  [ -n "$version" ] || { echo "no version in $manifest" >&2; exit 1; }
  image="$registry/tools/$id:$version"
  docker build -q --build-arg BASE=dcs-pis/tool-base:local --build-arg TOOL="${id#ref.}" -t "$image" \
    engine/reference_tools >/dev/null
  docker push -q "$image" >/dev/null
  digest=$(docker inspect --format '{{index .RepoDigests 0}}' "$image")
  "${sign[@]}" -m control_api.cosign_testing "http://$registry" "tools/$id" "${digest#*@}"
  echo "{\"repository\": \"tools/$id\", \"digest\": \"${digest#*@}\"}"
done
for folder in "$@"; do
  manifest="$folder/manifest.json"
  id=$(sed -n 's/^  "id": "\([^"]*\)",*$/\1/p' "$manifest")
  version=$(sed -n 's/^  "version": "\([^"]*\)",*$/\1/p' "$manifest")
  [ -n "$id" ] && [ -n "$version" ] || { echo "no id or version in $manifest" >&2; exit 1; }
  image="$registry/tools/$id:$version"
  docker build -q --build-arg BASE=dcs-pis/tool-base:local -f "$folder/Dockerfile" -t "$image" . >/dev/null
  docker push -q "$image" >/dev/null
  digest=$(docker inspect --format '{{index .RepoDigests 0}}' "$image")
  "${sign[@]}" -m control_api.cosign_testing "http://$registry" "tools/$id" "${digest#*@}"
  echo "{\"repository\": \"tools/$id\", \"digest\": \"${digest#*@}\"}"
done
