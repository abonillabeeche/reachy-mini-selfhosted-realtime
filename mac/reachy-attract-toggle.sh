#!/usr/bin/env bash
[ -f "$HOME/.config/reachy/env" ] && . "$HOME/.config/reachy/env"
# Toggle helper for Attract mode (see reachy-attract.sh).
#   reachy-attract-toggle start   → launch the attract loop in the background
#   reachy-attract-toggle stop    → stop it
#   reachy-attract-toggle toggle  → start if off, stop if on (SwiftBar one-click)
#   reachy-attract-toggle status  → prints "on" or "off"
set -euo pipefail

STATE_DIR="${TMPDIR:-/tmp}"
PID_FILE="${STATE_DIR}/reachy-attract.pid"
LOG_FILE="${STATE_DIR}/reachy-attract.log"
ATTRACT="$(cd "$(dirname "$(readlink "$0" || echo "$0")")" && pwd)/reachy-attract.sh"

is_running() {
  [ -f "$PID_FILE" ] || return 1
  local pid
  pid=$(<"$PID_FILE") || return 1
  kill -0 "$pid" 2>/dev/null
}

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
