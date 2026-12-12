#!/usr/bin/env bash
# Runs a tool image the way the sandbox will (plan D5, ADR-0083): read-only root, uid 10001, no network, no
# capabilities, no privilege gain, memory and PID caps, /dcs/in read-only and /dcs/out writable. Checks the exit code
# and, for 0, that /dcs/out/result.json is the tool's.
#
#   smoke.sh <image> <tool id> <version> [expected exit code] [params JSON]
set -euo pipefail
image=$1 tool=$2 version=$3 expect=${4:-0} params=${5:-'{}'}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/in" "$work/out"
chmod 0777 "$work/out"
cat > "$work/in/request.json" <<JSON
{"eri_version": "1.0", "run_id": "run_$(printf '%032d' 1)", "tenant_id": "t_smoke00000",
 "tool": {"id": "$tool", "version": "$version"}, "params": $params, "drp_snapshot_version": null,
 "db": {"dsn_env": "DCS_DB_DSN", "schema": "engine_api_v1"},
 "locale": {"currency": "INR", "timezone": "Asia/Kolkata", "number_format": "en_IN", "fiscal_year_start": "04-01"},
 "trigger": {"type": "contract_test", "by": null}, "deadline": "2030-01-01T00:00:00Z"}
JSON
code=0
docker run --rm --read-only --network none --cap-drop ALL --security-opt no-new-privileges --user 10001:10001 \
  --memory 256m --pids-limit 64 -v "$work/in:/dcs/in:ro" -v "$work/out:/dcs/out" "$image" > "$work/stdout" || code=$?
cat "$work/stdout"
if [ "$code" -ne "$expect" ]; then
  echo "smoke FAILED: $tool exited $code, expected $expect"
  exit 1
fi
if [ "$expect" -eq 0 ]; then
  python3 - "$work/out/result.json" "$tool" <<'PY'
import json, sys
result = json.load(open(sys.argv[1], encoding="utf-8"))
assert result["status"] == "ok" and result["tool_id"] == sys.argv[2], "not the tool's result"
PY
fi
echo "smoke ok: $tool exited $code"
