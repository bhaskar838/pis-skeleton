#!/usr/bin/env bash
# The Messy Data Corpus files other tools write (P1-T13b): Arjun Traders' MS Access database with Jackcess in a JVM
# container, and Brightpath's SPSS and Stata files with ReadStat (statistical.py). Everything else in
# fixtures/corpus comes from tests/corpus/build.py. Needs Docker and uv; on this project's PC, run it on the build
# server and copy the three files back. Usage: scripts/corpus/messy/build.sh
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/../../.." && pwd)"
out="$root/fixtures/corpus/c_arjun_traders"
MSYS_NO_PATHCONV=1 docker run --rm \
  -v "$here:/gen:ro" -v "$out:/out" -v dcs-corpus-m2:/root/.m2 \
  maven:3.9-eclipse-temurin-21 bash -c '
    set -euo pipefail
    cp -r /gen /tmp/gen && cd /tmp/gen
    mvn -q -B dependency:copy-dependencies -DoutputDirectory=lib
    java -cp "lib/*" Gen.java /out
    chown '"$(id -u):$(id -g)"' /out/billing_2016.mdb'
(cd "$root" && uv run --with pandas python scripts/corpus/messy/statistical.py)
ls -l "$out/billing_2016.mdb" "$root/fixtures/corpus/d_brightpath_agency/"*.sav "$root/fixtures/corpus/d_brightpath_agency/"*.dta
