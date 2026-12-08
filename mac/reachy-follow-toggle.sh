#!/usr/bin/env bash
[ -f "$HOME/.config/reachy/env" ] && . "$HOME/.config/reachy/env"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
# Toggle helper for face-following (daemon-side visual head tracking).
#   reachy-follow-toggle start   → head follows the nearest face
#   reachy-follow-toggle stop    → head stops following
#   reachy-follow-toggle toggle  → flip (SwiftBar one-click)
#   reachy-follow-toggle status  → prints "on" or "off"
#
# This drives the daemon's own tracking (POST /api/media/tracking/{enable,disable}),
# the same "follow face" behaviour the robot normally has — reachable directly
# from this Mac, no app dependency. The daemon exposes no read-back for the
# enabled flag, so the on/off state is cached locally (best-effort, like the
# happy/attract toggles); a daemon restart resets tracking to off.
set -euo pipefail

: "${ROBOT_IP:=10.0.0.20}"
BASE="http://${ROBOT_IP}:8000"
STATE_FILE="${REACHY_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/reachy}/reachy-follow.state"
mkdir -p "$(dirname "$STATE_FILE")"

start() {
  local out
  out=$(curl -sS --max-time 5 -X POST "${BASE}/api/media/tracking/enable" \
    -H "Content-Type: application/json" -d '{"weight":1.0}' 2>/dev/null || true)
  if echo "$out" | grep -q '"enabled": *true'; then
    echo on > "$STATE_FILE"; echo "following on"
  else
    # e.g. {"status":"unavailable"} when no camera — don't claim success
    echo off > "$STATE_FILE"; echo "could not enable (camera available?) — ${out:-no response}"; exit 1
  fi
}

stop() {
  curl -sS --max-time 5 -X POST "${BASE}/api/media/tracking/disable" >/dev/null 2>&1 || true
  echo off > "$STATE_FILE"; echo "following off"
}

status() {
  [ -f "$STATE_FILE" ] && cat "$STATE_FILE" || echo off
}

case "${1:-status}" in
  start)  start ;;
  stop)   stop ;;
  toggle) if [ "$(status)" = "on" ]; then stop; else start; fi ;;
  status) status ;;
  *) echo "usage: reachy-follow-toggle {start|stop|toggle|status}"; exit 2 ;;
esac
