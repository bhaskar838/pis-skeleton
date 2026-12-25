#!/bin/sh
# Before removing. deb: "remove", or "upgrade" before another version comes; rpm: how many versions will be left.
set -e

case "$1" in
  remove | 0) ;;
  *) exit 0 ;;
esac

# There is no script for after the removal: with one, dpkg would remember the package, and take a new install for an
# update.
if [ -d /run/systemd/system ]; then systemctl stop dcs-bridge.service; fi
systemctl disable --quiet dcs-bridge.service
# Its keys and all it keeps (ADR-0182). When that fails, so does the removal: what is left could be read by nobody else
# than an administrator, who sees here that it is left.
dcs-bridge wipe
