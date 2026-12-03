#!/bin/sh
# tusd file hook (ADR-0014). tusd runs this as hooks/<event> with the hook request JSON on stdin and reads the
# hook response JSON from stdout; a non-zero exit fails the hook (pre-create then refuses the upload).
#
# Why a file hook and not -hooks-http: tusd prints the -hooks-http URL in its startup log, and it cannot send a
# static header, so a key would have to sit in the URL and end up in logs. Here the key travels in a header and
# never appears in a URL, a log line or the image.
set -eu

: "${DCS_TUS_HOOK_SECRET:?DCS_TUS_HOOK_SECRET is not set}"
url="${DCS_TUS_HOOK_URL:-http://control-api:8000/internal/tus/hooks}"

body="$(mktemp)"
trap 'rm -f "$body"' EXIT
cat > "$body"

# A few quick retries for a restarting control-api; post-finish is idempotent on the API side.
attempt=1
while :; do
  if wget -q -T 10 -O - \
    --header "Content-Type: application/json" \
    --header "X-DCS-Hook-Key: ${DCS_TUS_HOOK_SECRET}" \
    --post-file "$body" \
    "$url"; then
    exit 0
  fi
  [ "$attempt" -ge 3 ] && exit 1
  attempt=$((attempt + 1))
  sleep 2
done
