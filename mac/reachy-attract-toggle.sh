#!/usr/bin/env bash
[ -f "$HOME/.config/reachy/env" ] && . "$HOME/.config/reachy/env"
# Toggle helper for Attract mode (see reachy-attract.sh).
#   reachy-attract-toggle start   → launch the attract loop in the background
#   reachy-attract-toggle stop    → stop it
#   reachy-attract-toggle toggle  → start if off, stop if on (SwiftBar one-click)
#   reachy-attract-toggle status  → prints "on" or "off"
set -euo pipefail

# Persistent state dir, NOT $TMPDIR: macOS purges $TMPDIR files untouched for
# ~3 days, which orphaned a long-running worker (status said "off", stop was a
# no-op, and it kept firing moves for weeks).
STATE_DIR="${REACHY_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/reachy}"
mkdir -p "$STATE_DIR"
PID_FILE="${STATE_DIR}/reachy-attract.pid"
LOG_FILE="${STATE_DIR}/reachy-attract.log"
ATTRACT="$(cd "$(dirname "$(readlink "$0" || echo "$0")")" && pwd)/reachy-attract.sh"

WORKER_RE='/reachy-attract\.sh( |$)'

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

start() {
  if is_running; then
    echo "already running (pid $(<"$PID_FILE"))"
    return 0
  fi
  nohup "$ATTRACT" </dev/null >>"$LOG_FILE" 2>&1 &
  echo $! > "$PID_FILE"
  disown 2>/dev/null || true
  sleep 1
  is_running && echo "attract on (pid $(<"$PID_FILE"))" || { echo "failed to start; see $LOG_FILE"; exit 1; }
}

stop() {
  if is_running; then
    local pid
    pid=$(<"$PID_FILE")
    kill -TERM "$pid" 2>/dev/null || true
    pkill -TERM -P "$pid" 2>/dev/null || true
    for _ in 1 2 3 4 5; do
      is_running || break
      sleep 1
    done
    is_running && kill -KILL "$pid" 2>/dev/null || true
    kill_strays TERM
    rm -f "$PID_FILE"
  else
    rm -f "$PID_FILE"
  fi
  # Restore wake state: motors on, face tracking on (head follows faces again).
  local base="http://${ROBOT_IP}:8000"
  curl -sS --max-time 5 -X POST "${base}/api/motors/set_mode/enabled" >/dev/null 2>&1 || true
  curl -sS --max-time 5 -X POST "${base}/api/media/tracking/enable" >/dev/null 2>&1 || true
  echo "attract off"
}

case "${1:-status}" in
  start)  start ;;
  stop)   stop ;;
  toggle) if is_running; then stop; else start; fi ;;
  status) if is_running; then echo "on"; else echo "off"; fi ;;
  *) echo "usage: reachy-attract-toggle {start|stop|toggle|status}"; exit 2 ;;
esac
