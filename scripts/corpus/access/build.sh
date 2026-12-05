#!/usr/bin/env bash
# Regenerates the MS Access fixtures (P1-T6a) into services/parse_worker/tests/corpus/access with Jackcess in a JVM
# container: no Access, no Windows. Usage: scripts/corpus/access/build.sh
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/../../.." && pwd)"
out="$root/services/parse_worker/tests/corpus/access"
mkdir -p "$out"
MSYS_NO_PATHCONV=1 docker run --rm \
  -v "$here:/gen:ro" -v "$out:/out" -v dcs-corpus-m2:/root/.m2 \
  maven:3.9-eclipse-temurin-21 bash -c '
    set -euo pipefail
    cp -r /gen /tmp/gen && cd /tmp/gen
    mvn -q -B dependency:copy-dependencies -DoutputDirectory=lib
    java -cp "lib/*" Gen.java /out
    chown '"$(id -u):$(id -g)"' /out/*.mdb /out/*.accdb 2>/dev/null || true'
ls -l "$out"
