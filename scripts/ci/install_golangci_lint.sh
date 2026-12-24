#!/usr/bin/env bash
# golangci-lint at the version this repository is linted with, checked against its release's checksums, into the
# folder given (default ~/.local/bin). CI and the build server run this.
set -euo pipefail
VERSION=2.16.0
declare -A SHA256=(
  [amd64]=9bb2f6f4a1d527a30f4dbf185efcb6435e86578f3bef62eb0a476467ca15e758
  [arm64]=528fd13315d32c624407cbd1f8e0193cbb469c3911ff5c998fbc5a40091e1066
)
into=${1:-$HOME/.local/bin}
case "$(uname -m)" in
  x86_64) arch=amd64 ;;
  aarch64 | arm64) arch=arm64 ;;
  *) echo "no pinned build for $(uname -m)" >&2; exit 1 ;;
esac
name=golangci-lint-$VERSION-linux-$arch
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
curl -sSfL -o "$work/$name.tar.gz" "https://github.com/golangci/golangci-lint/releases/download/v$VERSION/$name.tar.gz"
echo "${SHA256[$arch]}  $work/$name.tar.gz" | sha256sum -c -
tar -xzf "$work/$name.tar.gz" -C "$work"
mkdir -p "$into"
install -m 755 "$work/$name/golangci-lint" "$into/golangci-lint"
