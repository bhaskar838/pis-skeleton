#!/usr/bin/env bash
# Installs gVisor's runsc from gVisor's signed apt repository and registers it with Docker as the runtime `runsc`
# (ADR-0113): the build server and CI run every tool under it, and a launcher set to runsc refuses to start where the
# daemon lacks it. Ubuntu or Debian, x86_64 or arm64; needs sudo. Idempotent.
#
#   scripts/install_gvisor.sh                          the current release
#   GVISOR_VERSION=20251215.0 scripts/install_gvisor.sh  a pinned one (apt's version of the runsc package)
set -euo pipefail
keyring=/usr/share/keyrings/gvisor-archive-keyring.gpg
if [ ! -s "$keyring" ]; then
  curl -fsSL https://gvisor.dev/archive.key | sudo gpg --dearmor --yes -o "$keyring"
fi
echo "deb [arch=$(dpkg --print-architecture) signed-by=$keyring] https://storage.googleapis.com/gvisor/releases release main" |
  sudo tee /etc/apt/sources.list.d/gvisor.list >/dev/null
sudo apt-get update -q
sudo apt-get install -y -q --no-install-recommends "runsc${GVISOR_VERSION:+=$GVISOR_VERSION}"
# Adds runsc under "runtimes" in /etc/docker/daemon.json and keeps everything else there.
sudo runsc install
# Docker reloads its runtimes on SIGHUP, so running containers keep running; a restart only if that was not enough.
sudo systemctl reload docker
if ! docker info --format '{{json .Runtimes}}' | grep -q '"runsc"'; then
  sudo systemctl restart docker
fi
docker info --format '{{json .Runtimes}}' | grep -q '"runsc"' || { echo "Docker does not list runsc" >&2; exit 1; }
runsc --version | head -1
