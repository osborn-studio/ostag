#!/usr/bin/env bash
# Bind the synthetic humans with the product's own CLI, then start the central work monitor. Idempotent. Needs setup.sh to have run.
set -euo pipefail
source "$(dirname "$0")/env.sh"
HERE="$(cd "$(dirname "$0")" && pwd)"
[[ -x "$WORK/.venv/bin/ostag" ]] || { echo "run setup.sh first" >&2; exit 1; }
mkdir -p "$RUN_DIR/home/tmp" "$RUN_DIR/data" "$RUN_DIR/cli" "$LOG_DIR" "$EVIDENCE_ROOT"
if (exec 3<>"/dev/tcp/127.0.0.1/$MONITOR_PORT") 2>/dev/null && [[ ! -f "$RUN_DIR/monitor.pid" ]]; then
  echo "port $MONITOR_PORT is taken by something this skill did not start; refusing" >&2; exit 1
fi
bind() { # actor private_chat instance display role
  ( cd "$RUN_DIR/cli" && env -i PATH="$PATH" HOME="$RUN_DIR/home" OSTAG_MONITOR_SERVER_DB="$RUN_DIR/data/work_monitor.sqlite3" \
    ostag monitor access bind-instance --platform feishu --actor "$1" --private-chat "$2" --instance "$3" --display-name "$4" --role "$5" --json ) >>"$LOG_DIR/bind.log" 2>&1 \
    || { echo "bind $1 failed; see $LOG_DIR/bind.log" >&2; exit 1; }
}
if [[ ! -f "$RUN_DIR/bound" ]]; then
  bind u_alice oc_alice local-a "Alice (member)" member
  bind u_boss oc_boss local-b "Boss (admin)" admin
  touch "$RUN_DIR/bound"
fi
[[ -f "$RUN_DIR/monitor.pid" ]] || "$HERE/services.sh" start monitor
echo "ready: work monitor http://127.0.0.1:$MONITOR_PORT"
