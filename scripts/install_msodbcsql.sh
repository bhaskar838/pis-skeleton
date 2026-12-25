#!/usr/bin/env bash
# Installs Microsoft's ODBC Driver 18 for SQL Server, which the SQL Server connector reads through (ADR-0186): in the
# acquire worker's image (infra/docker/python.Dockerfile), on CI's machines and on the build server. From Microsoft's
# signed apt repository, held to the key kept beside the Dockerfile; its packages for Debian 12 are the same on Ubuntu.
# x86_64 or arm64. Running it accepts the driver's licence terms for DCS (ACCEPT_EULA). Idempotent.
#
#   scripts/install_msodbcsql.sh [the key's file]
set -euo pipefail
key=${1:-$(dirname "$0")/../infra/docker/microsoft.asc}
as_root=$([ "$(id -u)" -eq 0 ] || echo sudo)
keyring=/usr/share/keyrings/dcs-microsoft.asc
$as_root install -m 0644 "$key" "$keyring"
echo "deb [arch=$(dpkg --print-architecture) signed-by=$keyring] https://packages.microsoft.com/debian/12/prod bookworm main" |
  $as_root tee /etc/apt/sources.list.d/dcs-msodbcsql.list >/dev/null
$as_root apt-get update -q
# A slim image leaves a package's documents out: the driver's licence stays with it
$as_root env ACCEPT_EULA=Y DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends \
  -o 'Dpkg::Options::=--path-include=/usr/share/doc/msodbcsql18/*' msodbcsql18
test -s /usr/share/doc/msodbcsql18/LICENSE.txt
grep -q '^\[ODBC Driver 18 for SQL Server\]' /etc/odbcinst.ini
