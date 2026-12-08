#!/usr/bin/env bash
[ -f "$HOME/.config/reachy/env" ] && . "$HOME/.config/reachy/env"
# Toggle helper for the SwiftBar plugin.
#   reachy-listen-toggle start   → launch reachy-listen in the background
#   reachy-listen-toggle stop    → kill any running listen session (cleans up + restarts app)
#   reachy-listen-toggle status  → prints "on" or "off"
set -euo pipefail

# Persistent state dir, NOT $TMPDIR: macOS purges $TMPDIR files untouched for
# ~3 days, which orphaned a long-running worker (status said "off", stop was a
# no-op, and it kept firing moves for weeks).
STATE_DIR="${REACHY_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/reachy}"
mkdir -p "$STATE_DIR"
PID_FILE="${STATE_DIR}/reachy-listen.pid"
LOG_FILE="${STATE_DIR}/reachy-listen.log"
LISTEN="$(cd "$(dirname "$(readlink "$0" || echo "$0")")" && pwd)/reachy-listen.sh"

WORKER_RE='/reachy-listen\.sh( |$)'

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
    if is_running; then
      echo "already running (pid $(<"$PID_FILE"))"
      exit 0
    fi
    # Detach: macOS lacks setsid, so use nohup + disown.
    # The launched reachy-listen.sh has a trap that re-acquires media on exit.
    nohup "$LISTEN" </dev/null >>"$LOG_FILE" 2>&1 &
    echo $! > "$PID_FILE"
    disown 2>/dev/null || true
    sleep 1
    is_running && echo "listening (pid $(<"$PID_FILE"))" || { echo "failed to start; see $LOG_FILE"; exit 1; }
    ;;
  stop)
    if ! is_running; then
      echo "not running"
      rm -f "$PID_FILE"
      exit 0
    fi
    pid=$(<"$PID_FILE")
    # SIGINT triggers the trap in reachy-listen.sh (like Ctrl-C).
    kill -INT "$pid" 2>/dev/null || true
    # Also kill children (ssh + play) in case the parent trap misses them.
    pkill -INT -P "$pid" 2>/dev/null || true
    # Give it up to 8s to clean up (restart conv app takes ~3-5s).
    for _ in 1 2 3 4 5 6 7 8; do
      is_running || break
      sleep 1
    done
    if is_running; then
      # Escalate
      kill -TERM -"$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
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
    echo "usage: reachy-listen-toggle {start|stop|status}"; exit 2 ;;
esac
