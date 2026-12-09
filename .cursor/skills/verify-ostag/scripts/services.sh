#!/usr/bin/env bash
# services.sh start|stop|restart monitor. The central work monitor (the Docker image's CMD, run directly) under env -i, loopback only.
set -uo pipefail
source "$(dirname "$0")/env.sh"
cmd="${1:-}"; name="${2:-}"; pidf="$RUN_DIR/$name.pid"
mkdir -p "$RUN_DIR/home/tmp" "$RUN_DIR/data" "$LOG_DIR"
spawn() { # port, then the command
  local port="$1"; shift
  # cwd is the work copy, so a stray cwd (the real checkout) can never shadow the code under test
  ( cd "$WORK" && exec setsid "$@" ) >>"$LOG_DIR/$name.log" 2>&1 & echo $! >"$pidf"
  for _ in $(seq 1 60); do
    (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null && return 0
    kill -0 "$(cat "$pidf")" 2>/dev/null || break
    sleep 0.5
  done
  echo "$name not ready on $port; see $LOG_DIR/$name.log" >&2; return 1
}
stop() {
  local pid; pid="$(cat "$pidf" 2>/dev/null || true)"
  [[ -n "$pid" ]] || return 0
  kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null
  for _ in $(seq 1 40); do kill -0 "$pid" 2>/dev/null || { rm -f "$pidf"; return 0; }; sleep 0.25; done
  kill -KILL -- "-$pid" 2>/dev/null; rm -f "$pidf"
}
case "$cmd:$name" in
  start:monitor)
    spawn "$MONITOR_PORT" env -i PATH="$PATH" HOME="$RUN_DIR/home" TMPDIR="$RUN_DIR/home/tmp" \
      OSTAG_MONITOR_SERVER_DB="$RUN_DIR/data/work_monitor.sqlite3" \
      OSTAG_MONITOR_INSTANCE_SECRETS="{\"local-a\":\"$SECRET_A\",\"local-b\":\"$SECRET_B\",\"local-c\":\"$SECRET_C\"}" \
      OSTAG_MONITOR_HUMAN_CREDENTIALS="{\"$TOKEN_MEMBER\":{\"platform\":\"feishu\",\"actor_id\":\"u_alice\",\"destination_id\":\"oc_alice\",\"chat_type\":\"private\"},\"$TOKEN_ADMIN\":{\"platform\":\"feishu\",\"actor_id\":\"u_boss\",\"destination_id\":\"oc_boss\",\"chat_type\":\"private\"},\"$TOKEN_UNBOUND\":{\"platform\":\"feishu\",\"actor_id\":\"u_mallory\",\"destination_id\":\"oc_mallory\",\"chat_type\":\"private\"}}" \
      OSTAG_MONITOR_ADMIN_TOKEN=synthetic-admin-token OSTAG_MONITOR_SCHEDULER_ENABLED=false OSTAG_OPERATIONAL_REPORT_ENABLED=true \
      "$WORK/.venv/bin/uvicorn" --app-dir "$WORK" ostag.work_monitor.server:app --host 127.0.0.1 --port "$MONITOR_PORT" --workers 1 ;;
  stop:*) stop ;;
  restart:monitor) stop; "$0" start monitor ;;
  *) echo "usage: $0 start|stop|restart monitor" >&2; exit 2 ;;
esac
