#!/usr/bin/env bash
# The Bridge Agent's installers as an owner meets them (ADR-0183): two releases built for this system and signed with keys
# made for the test, then a computer from installing to removing (bridge_agent/internal/installed), which on Linux has
# unixODBC and SQLite's driver for it (unixodbc, libsqliteodbc). For a computer that
# may be thrown away: CI's, or the build server's Linux, where the test leaves only the account dcs-bridge.
#   scripts/ci/bridge_installers.sh [folder to leave the installers in]
set -euo pipefail
cd "$(dirname "$0")/../.."
work=$(mktemp -d); out=${1:-$work/installers}; mkdir -p "$out"
trap 'rm -rf "$work"' EXIT
agent=bridge_agent/packaging

openssl ecparam -name prime256v1 -genkey -noout -out "$work/update.pem" 2> /dev/null
DCS_BRIDGE_UPDATE_KEYS=test=$(openssl ec -in "$work/update.pem" -pubout -outform DER 2> /dev/null | base64 | tr -d '\n')
export DCS_BRIDGE_UPDATE_KEYS
export DCS_BRIDGE_WITHOUT_ODBC=1  # what reads data sources on Linux is built for this computer's processor alone

case "$(uname -s)" in
  MINGW* | MSYS*)
    # a certificate that this computer alone trusts
    DCS_BRIDGE_CERTIFICATE=$(pwsh -NoProfile -Command "
      \$ErrorActionPreference = 'Stop'
      \$made = New-SelfSignedCertificate -Type CodeSigningCert -Subject 'CN=DCS test' -CertStoreLocation Cert:\\LocalMachine\\My
      foreach (\$name in 'Root', 'TrustedPublisher') {
        \$store = Get-Item Cert:\\LocalMachine\\\$name; \$store.Open('ReadWrite'); \$store.Add(\$made); \$store.Close()
      }
      \$made.Thumbprint" | tr -d '\r')
    export DCS_BRIDGE_CERTIFICATE DCS_BRIDGE_SIGN="pwsh -NoProfile -File $PWD/$agent/windows/sign.ps1"
    package() { pwsh -NoProfile -File "$agent/windows/build.ps1" -Version "$1" -Programs "$2" -Out "$out"; }
    as_admin() { "$@"; } ;;
  *)
    export GNUPGHOME="$work/gpg" SIGNING_KEY="$work/packages.asc"; mkdir -m 700 "$GNUPGHOME"
    gpg --batch --quiet --passphrase '' --quick-gen-key "DCS test <test@example.test>" rsa3072 sign 1d
    gpg --batch --armor --export-secret-keys > "$SIGNING_KEY"
    package() { DCS_BRIDGE_VERSION=$1 bash scripts/go.sh packages "$2" "$out"; }
    as_admin() { sudo env "DCS_INSTALLERS=$DCS_INSTALLERS" "$@"; } ;;
esac

for version in 1.0.0 1.0.1; do
  DCS_BRIDGE_VERSION=$version bash scripts/go.sh agent "$work/$version"
  package "$version" "$work/$version"
done
ls -l "$out"

if command -v rpm > /dev/null; then
  gpg --batch --armor --export > "$work/public.asc"
  mkdir "$work/rpm"; rpm --dbpath "$work/rpm" --import "$work/public.asc"
  for one in "$out"/*.rpm; do rpm --dbpath "$work/rpm" --checksig --verbose "$one"; rpm -qpl "$one"; done
fi

DCS_INSTALLERS=$(cd "$out" && { pwd -W 2> /dev/null || pwd; }); export DCS_INSTALLERS
test=$work/installed.test$(go env GOEXE)
(cd bridge_agent && go test -c -tags installed -o "$test" ./internal/installed)
cd bridge_agent/internal/installed && as_admin "$test" -test.v -test.timeout 20m
