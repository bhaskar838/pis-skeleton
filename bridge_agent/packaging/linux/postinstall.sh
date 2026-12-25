#!/bin/sh
# After installing. deb: "configure", and the version that was there; rpm: how many versions are there now.
set -e

if ! getent passwd dcs-bridge > /dev/null; then
  useradd --system --user-group --no-create-home --home-dir /var/lib/dcs-bridge --shell /usr/sbin/nologin \
    --comment "DCS Bridge" dcs-bridge
fi

case "$1:$2" in
  configure: | 1:*) first=yes ;;
  *) first= ;; # an update: an administrator who turned the service off meant it
esac

if [ -n "$first" ]; then systemctl enable --quiet dcs-bridge.service; fi
[ -d /run/systemd/system ] || exit 0 # not a running system, but an image of one: it starts with the machine
systemctl daemon-reload
if [ -n "$first" ]; then
  systemctl start dcs-bridge.service
  echo "DCS Bridge is running. Pair it with: sudo dcs-bridge pair <code>"
else
  systemctl try-restart dcs-bridge.service
fi
