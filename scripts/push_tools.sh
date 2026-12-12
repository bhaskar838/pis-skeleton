#!/usr/bin/env bash
# Builds the tool base image and every reference tool, pushes them to the dev registry (compose's `registry`,
# 127.0.0.1:5000) and prints what M-09 imports for each (POST /v1/admin/registry/tools, ADR-0085): one JSON line
# with the repository and the digest. A tag only names the push; the import is by digest.
#
#   scripts/push_tools.sh [registry host:port]
set -euo pipefail
registry=${1:-localhost:5000}
cd "$(dirname "$0")/.."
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
  echo "{\"repository\": \"tools/$id\", \"digest\": \"${digest#*@}\"}"
done
