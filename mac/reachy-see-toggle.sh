#!/usr/bin/env bash
[ -f "$HOME/.config/reachy/env" ] && . "$HOME/.config/reachy/env"
# SwiftBar toggle for `reachy see`. Mirrors reachy-listen-toggle.sh.
set -euo pipefail

# Persistent state dir, NOT $TMPDIR: macOS purges $TMPDIR files untouched for
# ~3 days, which orphaned a long-running worker (status said "off", stop was a
# no-op, and it kept firing moves for weeks).
STATE_DIR="${REACHY_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/reachy}"
mkdir -p "$STATE_DIR"
PID_FILE="${STATE_DIR}/reachy-see.pid"
LOG_FILE="${STATE_DIR}/reachy-see.log"
SEE="$(cd "$(dirname "$(readlink "$0" || echo "$0")")" && pwd)/reachy-see.sh"

WORKER_RE='/reachy-see\.sh( |$)'

is_running() {
  local pid=""
  [ -f "$PID_FILE" ] && pid=$(<"$PID_FILE")
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then return 0; fi
  # PID file missing/stale: adopt a stray worker so status/stop still see it.
  pid=$(pgrep -f "$WORKER_RE" 2>/dev/null | head -1)
  [ -n "$pid" ] || return 1
  echo "$pid" > "$PID_FILE"
}

# Kill any other worker instances (strays from a lost PID file).
kill_strays() { pkill -"${1:-TERM}" -f "$WORKER_RE" 2>/dev/null || true; }

case "${1:-status}" in
  start)
    if is_running; then echo "already running"; exit 0; fi
    nohup "$SEE" </dev/null >>"$LOG_FILE" 2>&1 &
    echo $! > "$PID_FILE"
    disown 2>/dev/null || true
    sleep 1
    is_running && echo "watching (pid $(<"$PID_FILE"))" || { echo "failed; see $LOG_FILE"; exit 1; }
    ;;
  stop)
    if ! is_running; then echo "not running"; rm -f "$PID_FILE"; exit 0; fi
    pid=$(<"$PID_FILE")
    kill -INT "$pid" 2>/dev/null || true
    pkill -INT -P "$pid" 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8; do is_running || break; sleep 1; done
    if is_running; then
      kill -TERM "$pid" 2>/dev/null || true
      pkill -TERM -P "$pid" 2>/dev/null || true
      sleep 2
    fi
    kill_strays INT
    rm -f "$PID_FILE"
    echo "stopped"
    ;;
  status)
    if is_running; then echo "on"; else echo "off"; fi
    ;;
  *)
    echo "usage: reachy-see-toggle {start|stop|status}"; exit 2 ;;
esac
