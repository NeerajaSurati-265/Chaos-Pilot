#!/bin/sh
# Headless Locust run. LOADGEN_MODE=steady|peak, LOADGEN_DURATION (e.g. 60s, 5m),
# TARGET_URL (the frontend), optional LOADGEN_USERS to override the user count.
set -eu
MODE="${LOADGEN_MODE:-steady}"
case "$MODE" in
  steady) USERS="${LOADGEN_USERS:-3}"; RATE=1 ;;
  peak) USERS="${LOADGEN_USERS:-30}"; RATE=5 ;;
  *) echo "LOADGEN_MODE must be steady or peak, got '$MODE'" >&2; exit 2 ;;
esac
export LOADGEN_MODE="$MODE"
exec locust -f /loadgen/locustfile.py --headless \
  --host "${TARGET_URL:-http://frontend:8000}" \
  -u "$USERS" -r "$RATE" --run-time "${LOADGEN_DURATION:-60s}" \
  --only-summary --csv /results/locust --exit-code-on-error 0
