#!/usr/bin/env bash
# Health check all services (localhost). Exit 1 if any is down.
set -u
T="${TRANSLATE_PORT:-5002}"; A="${WORKER_API_PORT:-8788}"; P="${PANEL_PORT:-8790}"; fail=0
for pair in "translate:$T" "api:$A" "panel:$P"; do
  name="${pair%%:*}"; port="${pair##*:}"
  if out="$(curl -fsS --max-time 5 "http://127.0.0.1:$port/health" 2>/dev/null)"; then
    echo "$name OK $out"
  else echo "$name DOWN (port $port)"; fail=1; fi
done
exit $fail
