#!/usr/bin/env bash
# Stop only what this skill started, delete $RUN_DIR (monitor DB, CLI working directory, home, pids) and the private work copy. Evidence, logs and caches stay.
set -uo pipefail
source "$(dirname "$0")/env.sh"
for f in "$RUN_DIR"/*.pid; do [[ -f "$f" ]] && "$(dirname "$0")/services.sh" stop "$(basename "$f" .pid)"; done
if [[ "${1:-}" == "keep-work" ]]; then chmod -R u+rwX "$RUN_DIR" 2>/dev/null || true; rm -rf "$RUN_DIR"; echo "services stopped; work copy kept for the host rerun"; exit 0; fi
chmod -R u+rwX "$RUN_DIR" "$WORK" "$VERIFY_ROOT/hosthome" 2>/dev/null || true
rm -rf "$RUN_DIR" "$WORK" "$VERIFY_ROOT/hosthome" "$VERIFY_ROOT/ns-failures.txt"
echo "stopped; evidence kept in $EVIDENCE_ROOT"
ls -1 "$EVIDENCE_ROOT" 2>/dev/null | tail -5
