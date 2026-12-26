#!/usr/bin/env bash
# Go's half of the monorepo (ADR-0157): `make`, CI and the build server's gate all run this, so they check alike.
#   scripts/go.sh tools       build the pinned code generators and checkers into .tools/go
#   scripts/go.sh codegen     regenerate the Bridge Protocol's Go and Python code
#   scripts/go.sh check       the generated code is current; the contract's lint, format and compatibility; tidy modules
#   scripts/go.sh lint        golangci-lint over every module
#   scripts/go.sh test        every module's tests with the race detector
#   scripts/go.sh fuzz [20s]  every fuzz test for that long, on inputs it makes up (`test` runs their examples alone)
#   scripts/go.sh vuln        govulncheck: known vulnerabilities in what our code calls (reads vuln.go.dev)
#   scripts/go.sh licences    every dependency's licence is one we may ship
#   scripts/go.sh agent DIR   build the agent's programs into DIR, for Windows (with its 32-bit ODBC helper) and Linux,
#                             named as scripts/bridge_release.py takes them. Its environment sets what a release is built
#                             with: DCS_BRIDGE_VERSION, DCS_BRIDGE_UPDATE_KEYS (as control-api's), DCS_BRIDGE_RELAY,
#                             DCS_BRIDGE_DOWNLOADS; DCS_BRIDGE_SIGN, a command that signs the Windows program it is given
#   scripts/go.sh odbc DIR    build into DIR the program ODBC drivers run in on Linux, for this computer's processor (a
#                             Linux of that processor alone can). `agent` puts it into the agent: this computer's it
#                             builds itself, others it takes from the folder DCS_BRIDGE_ODBC. A release without one of
#                             them is refused, but for DCS_BRIDGE_WITHOUT_ODBC=1 (a test's)
#   scripts/go.sh packages PROGRAMS DIR   the deb and rpm of the programs `agent` put there, into DIR, for the same
#                             DCS_BRIDGE_VERSION; signed when SIGNING_KEY names an OpenPGP key's file (NFPM_PASSPHRASE)
#   scripts/go.sh baseline    keep the contract as released: later changes are checked against it (at a phase's gate)
set -euo pipefail
cd "$(dirname "$0")/.."
command -v go > /dev/null || { echo "Go is not installed: see README.md, Go" >&2; exit 1; }
export GOTOOLCHAIN=local  # the version go.work names, never one fetched behind our back
BIN="$PWD/.tools/go"
BASELINE=contracts/bridge/v1/released.binpb
# MPL-2.0 is MySQL's driver's alone: shipped unchanged, its source's address in the notices (the founder's yes, ADR-0184)
LICENCES=Apache-2.0,MIT,BSD-2-Clause,BSD-3-Clause,ISC,Unlicense,MPL-2.0
modules() { go list -m -f '{{.Dir}}'; }

tools() {
  mkdir -p "$BIN"
  # buf and the checkers have a module of their own; the generators belong to the protocol's, at its libraries' versions
  (cd packages/go/tools && GOWORK=off GOBIN="$BIN" go install tool)
  (cd packages/go/bridge_protocol && GOWORK=off GOBIN="$BIN" go install tool)
}

# one of them alone: go-licenses for a build's notices, nfpm for its packages
tool() { mkdir -p "$BIN"; (cd packages/go/tools && GOWORK=off GOBIN="$BIN" go install "$1"); }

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
  # with the tests that need a database (tests/bridge runs them) or a computer of their own (ADR-0183)
  for dir in $(modules); do
    (cd "$dir" && golangci-lint run --build-tags integration,odbcstandin,installed --config "$OLDPWD/.golangci.yml" ./...)
  done
  on_windows golangci-lint run --build-tags installed --config ../.golangci.yml ./...
}

each() { local dir; for dir in $(modules); do (cd "$dir" && "$@"); done; }
# Most agents run on Windows, and what is written for one system is not seen when the other is checked.
on_windows() { (cd bridge_agent && GOOS=windows "$@"); }

# An ODBC driver is somebody's C, so on Linux it needs a program with cgo, which the agent, without, carries (ADR-0189).
# It runs with any glibc from this one on: Ubuntu 22.04's, Debian 12's and Red Hat 9's have it.
GLIBC=2.34
odbc() {
  local out needs
  if [ "$(go env GOHOSTOS)" != linux ]; then echo "a Linux computer builds this" >&2; exit 1; fi
  mkdir -p "$1"; out=$(cd "$1" && pwd)/dcs-bridge-odbc_linux_$(go env GOHOSTARCH)
  (cd bridge_agent && CGO_ENABLED=1 go build -trimpath -ldflags "-s -w" -o "$out" ./cmd/dcs-bridge-odbc)
  needs=$(objdump -T "$out" | grep -o 'GLIBC_[0-9.]*' | cut -d_ -f2 | sort -V | tail -1)
  if [ "$(printf '%s\n' "$GLIBC" "$needs" | sort -V | tail -1)" != "$GLIBC" ]; then
    echo "$out needs glibc $needs: older computers than this one could not run it" >&2; exit 1
  fi
}

# A 32-bit ODBC driver needs a 32-bit program, which the agent for Windows carries inside itself (ADR-0179).
agent() {
  local out helper=cmd/dcs-bridge/dcs-bridge-odbc32.exe flags="-s -w" of=dcs-pis.app/bridge/agent/internal
  local version=${DCS_BRIDGE_VERSION:-} keys=${DCS_BRIDGE_UPDATE_KEYS:-}
  # an agent without keys takes no update, ever: a program that says it is a release has them
  if [ -n "$version" ] && [ -z "$keys" ]; then echo "DCS_BRIDGE_UPDATE_KEYS: a release carries its keys" >&2; exit 1; fi
  set_to() { if [ -n "$2" ]; then flags+=" -X $1=$2"; fi; }
  set_to main.version "$version"
  set_to "$of/update.Keys" "${keys// /}"
  set_to "$of/config.Relay" "${DCS_BRIDGE_RELAY:-}"
  set_to "$of/config.Downloads" "${DCS_BRIDGE_DOWNLOADS:-}"
  signed() { if [ -n "${DCS_BRIDGE_SIGN:-}" ]; then bash -c "$DCS_BRIDGE_SIGN"' "$1"' sign "$1"; fi; }
  mkdir -p "$1"; out=$(cd "$1" && pwd)
  local arch drivers=${DCS_BRIDGE_ODBC:-}
  if [ -n "$drivers" ]; then drivers=$(cd "$drivers" && pwd); fi
  for arch in amd64 arm64; do
    rm -f "bridge_agent/cmd/dcs-bridge/dcs-bridge-odbc_linux_$arch"
    if [ -f "$drivers/dcs-bridge-odbc_linux_$arch" ]; then
      cp "$drivers/dcs-bridge-odbc_linux_$arch" bridge_agent/cmd/dcs-bridge/
    elif [ "$(go env GOHOSTOS)/$(go env GOHOSTARCH)" = "linux/$arch" ]; then
      odbc bridge_agent/cmd/dcs-bridge
    elif [ -n "$version" ] && [ "${DCS_BRIDGE_WITHOUT_ODBC:-}" != 1 ]; then
      echo "DCS_BRIDGE_ODBC: no dcs-bridge-odbc_linux_$arch there, which 'scripts/go.sh odbc' builds on such a Linux" >&2; exit 1
    else
      echo "the agent for Linux on $arch will read no ODBC data source: it was built elsewhere" >&2
    fi
  done
  export CGO_ENABLED=0
  tool github.com/google/go-licenses/v2
  (cd bridge_agent
   local system
   for system in windows linux; do
     GOOS=$system "$BIN/go-licenses" report --ignore dcs-pis.app --template packaging/notices.tpl ./cmd/dcs-bridge \
       > "$out/NOTICES-$system.txt" 2> "$out/notices.log" || { cat "$out/notices.log" >&2; exit 1; }
     rm "$out/notices.log"
     # and what every Go program has in it
     { printf '\n%s\n' "$(printf '=%.0s' {1..80})"; echo "$(go env GOVERSION) (BSD-3-Clause)"; echo https://go.dev/LICENSE; echo
       cat "$(go env GOROOT)/LICENSE"; } >> "$out/NOTICES-$system.txt"
   done
   GOOS=windows GOARCH=386 go build -trimpath -ldflags "-s -w" -o "$helper" ./cmd/dcs-bridge-odbc
   signed "$helper"  # before it goes into the agent: a computer that only runs signed programs runs this one too
   GOOS=windows GOARCH=amd64 go build -trimpath -tags odbc32 -ldflags "$flags" \
     -o "$out/dcs-bridge_windows_amd64.exe" ./cmd/dcs-bridge
   rm "$helper"
   signed "$out/dcs-bridge_windows_amd64.exe"
   for arch in amd64 arm64; do
     helper=cmd/dcs-bridge/dcs-bridge-odbc_linux_$arch
     GOOS=linux GOARCH=$arch go build -trimpath -tags "$([ ! -f "$helper" ] || echo odbcunix)" -ldflags "$flags" \
       -o "$out/dcs-bridge_linux_$arch" ./cmd/dcs-bridge
     rm -f "$helper"
   done)
  # the one for this machine says its version, or that the keys it was built with are none
  local here; here="$out/dcs-bridge_$(go env GOHOSTOS)_$(go env GOHOSTARCH)$(go env GOEXE)"
  if [ -f "$here" ]; then
    [ "$("$here" version)" = "${version:-0.0.0-dev}" ] || { echo "the program does not say its version" >&2; exit 1; }
  fi
}

packages() {
  local programs out arch name version=${DCS_BRIDGE_VERSION:?the version of the programs}
  programs=$(cd "$1" && pwd); mkdir -p "$2"; out=$(cd "$2" && pwd)
  tool github.com/goreleaser/nfpm/v2/cmd/nfpm
  for arch in amd64 arm64; do
    name="DCS-Bridge-$version-$([ $arch = amd64 ] && echo x64 || echo arm64)"
    for kind in deb rpm; do
      (cd bridge_agent/packaging/linux
       VERSION=$version ARCH=$arch PROGRAMS=$programs SIGNING_KEY=${SIGNING_KEY:-} \
         "$BIN/nfpm" package --packager $kind --target "$out/$name.$kind")
    done
  done
}

fuzz() {
  local dir file target
  for dir in $(modules); do
    (cd "$dir"
     { grep -rl --include='*_test.go' '^func Fuzz' . || [ $? = 1 ]; } | LC_ALL=C sort | while read -r file; do # 1: none
       for target in $(sed -n 's/^func \(Fuzz[A-Za-z0-9_]*\)(.*/\1/p' "$file"); do
         echo "== $(dirname "$file") $target"
         go test "$(dirname "$file")" -run '^$' -fuzz "^$target\$" -fuzztime "$1" < /dev/null || {
           # go test names the file it kept the input in, which a machine of CI's takes with it
           tail -n +1 "$(dirname "$file")/testdata/fuzz/$target"/* 2>/dev/null | cut -c1-2000
           exit 1
         }
       done
     done)
  done
}

case "${1:-}" in
  tools) tools ;;
  codegen) codegen ;;
  check) check ;;
  lint) lint ;;
  test) each go test -race -count=1 ./... ;;
  fuzz) fuzz "${2:-20s}" ;;
  vuln) tools; each "$BIN/govulncheck" ./...; on_windows "$BIN/govulncheck" ./... ;;
  licences)
    tools
    each "$BIN/go-licenses" check --ignore dcs-pis.app --allowed_licenses="$LICENCES" ./...
    on_windows "$BIN/go-licenses" check --ignore dcs-pis.app --allowed_licenses="$LICENCES" ./... ;;
  odbc) odbc "${2:?where to put it}" ;;
  agent) agent "${2:?where to put them}" ;;
  packages) packages "${2:?where the programs are}" "${3:?where to put them}" ;;
  baseline) tools; "$BIN/buf" build --path contracts/bridge --exclude-source-info -o "$BASELINE" ;;
  *) sed -n '2,22p' "$0" >&2; exit 2 ;;
esac
