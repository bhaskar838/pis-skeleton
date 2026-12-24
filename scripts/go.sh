#!/usr/bin/env bash
# Go's half of the monorepo (ADR-0157): `make`, CI and the build server's gate all run this, so they check alike.
#   scripts/go.sh tools       build the pinned code generators and checkers into .tools/go
#   scripts/go.sh codegen     regenerate the Bridge Protocol's Go and Python code
#   scripts/go.sh check       the generated code is current; the contract's lint, format and compatibility; tidy modules
#   scripts/go.sh lint        golangci-lint over every module
#   scripts/go.sh test        every module's tests with the race detector
#   scripts/go.sh vuln        govulncheck: known vulnerabilities in what our code calls (reads vuln.go.dev)
#   scripts/go.sh licences    every dependency's licence is one we may ship
#   scripts/go.sh baseline    keep the contract as released: later changes are checked against it (at a phase's gate)
set -euo pipefail
cd "$(dirname "$0")/.."
command -v go > /dev/null || { echo "Go is not installed: see README.md, Go" >&2; exit 1; }
export GOTOOLCHAIN=local  # the version go.work names, never one fetched behind our back
BIN="$PWD/.tools/go"
BASELINE=contracts/bridge/v1/released.binpb
LICENCES=Apache-2.0,MIT,BSD-2-Clause,BSD-3-Clause,ISC,Unlicense
modules() { go list -m -f '{{.Dir}}'; }

tools() {
  mkdir -p "$BIN"
  # buf and the checkers have a module of their own; the generators belong to the protocol's, at its libraries' versions
  (cd packages/go/tools && GOWORK=off GOBIN="$BIN" go install tool)
  (cd packages/go/bridge_protocol && GOWORK=off GOBIN="$BIN" go install tool)
}

generated() { find packages/go/bridge_protocol/bridge packages/py/dcs_contracts/src/dcs_contracts/bridge/v1 \
  -name '*.pb.go' -o -name '*_pb2.py*' | LC_ALL=C sort; }

codegen() { tools; "$BIN/buf" generate; }

check() {
  local before status=0
  tools
  "$BIN/buf" lint
  "$BIN/buf" format --path contracts/bridge --diff --exit-code
  if [ -f "$BASELINE" ]; then "$BIN/buf" breaking --path contracts/bridge --against "$BASELINE"; fi
  before=$(generated | xargs sha256sum)
  "$BIN/buf" generate
  if [ "$before" != "$(generated | xargs sha256sum)" ]; then
    echo "the generated code was not current: run 'make codegen' and commit it" >&2; status=1
  fi
  local dir
  for dir in $(modules) "$PWD/packages/go/tools"; do
    (cd "$dir" && GOWORK=off go mod tidy -diff) || { echo "$dir: run 'go mod tidy'" >&2; status=1; }
  done
  return $status
}

lint() {
  local dir
  # with the tests that need a database too (tests/bridge runs them)
  for dir in $(modules); do
    (cd "$dir" && golangci-lint run --build-tags integration --config "$OLDPWD/.golangci.yml" ./...)
  done
  on_windows golangci-lint run --config ../.golangci.yml ./...
}

each() { local dir; for dir in $(modules); do (cd "$dir" && "$@"); done; }
# Most agents run on Windows, and what is written for one system is not seen when the other is checked.
on_windows() { (cd bridge_agent && GOOS=windows "$@"); }

case "${1:-}" in
  tools) tools ;;
  codegen) codegen ;;
  check) check ;;
  lint) lint ;;
  test) each go test -race -count=1 ./... ;;
  vuln) tools; each "$BIN/govulncheck" ./...; on_windows "$BIN/govulncheck" ./... ;;
  licences)
    tools
    each "$BIN/go-licenses" check --ignore dcs-pis.app --allowed_licenses="$LICENCES" ./...
    on_windows "$BIN/go-licenses" check --ignore dcs-pis.app --allowed_licenses="$LICENCES" ./... ;;
  baseline) tools; "$BIN/buf" build --path contracts/bridge --exclude-source-info -o "$BASELINE" ;;
  *) sed -n '2,11p' "$0" >&2; exit 2 ;;
esac
