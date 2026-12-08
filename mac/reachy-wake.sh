#!/usr/bin/env bash
[ -f "$HOME/.config/reachy/env" ] && . "$HOME/.config/reachy/env"
# Wake Reachy: enables motors, smoothly lifts head to neutral over 5s, then
# starts the conversation app (which sees she's already awake and skips its
# own wake-up sequence — so no double-motion).
#
# Usage: ./reachy-wake.sh
#        ROBOT_IP=192.168.1.20 ./reachy-wake.sh
#        VOLUME=80 ./reachy-wake.sh    # override speaker level after wake
set -euo pipefail

: "${ROBOT_IP:=10.0.0.20}"
: "${VOLUME:=100}"
: "${APP:=reachy_mini_conversation_app}"
BASE="http://${ROBOT_IP}:8000"

echo "==> Checking Reachy at ${ROBOT_IP} …"
if ! curl -sS --max-time 5 -o /dev/null "${BASE}/api/daemon/status"; then
  echo "!! Daemon not reachable. Is Reachy powered on?"; exit 1
fi

# The Control app and `reachy listen` release the daemon's media pipeline —
# camera, mic and the :8443 WebRTC signalling server. `listen` re-acquires on
# exit; the Control app has no such hook in the daemon, so a crash or a quit
# that outruns the watcher in reachy-open-control.sh leaves it released. Waking
# into that gives a "running" app that is blind and deaf, and makes the
# tracking/enable at the end return "unavailable" — so re-acquire first.
ensure_media() {
  local i
  media_available && return 0
  echo "==> Media released (camera/mic/WebRTC down) — re-acquiring …"
  curl -sS --max-time 15 -X POST "${BASE}/api/media/acquire" >/dev/null 2>&1 || true
  for i in $(seq 1 10); do
    sleep 1
    media_available && return 0
  done
  return 1
}

media_available() {
  curl -sS --max-time 5 "${BASE}/api/media/status" 2>/dev/null | \
    python3 -c "import sys,json; sys.exit(0 if json.load(sys.stdin).get('available') else 1)" 2>/dev/null
}

# Wait up to 30 s for the conversation app to reach "running" state.
wait_app_running() {
  local i state
  for i in $(seq 1 15); do
    state=$(curl -sS --max-time 5 "${BASE}/api/apps/current-app-status" 2>/dev/null | \
      python3 -c "import sys,json; d=json.load(sys.stdin); print((d or {}).get('state') or '')" 2>/dev/null || true)
    [ "$state" = "running" ] && return 0
    sleep 2
  done
  return 1
}

RUNNING=$(curl -sS --max-time 5 "${BASE}/api/apps/current-app-status" | \
  python3 -c "import sys,json; d=json.load(sys.stdin); print((d or {}).get('state') or '')")

if [ "$RUNNING" = "running" ]; then
  # App is running (possibly in sleep state, head down). Stop it first so the
  # head servo is released — the running app fights any REST goto we send.
  echo "==> Stopping conversation app (releasing head servo) …"
  curl -sS --max-time 15 -X POST "${BASE}/api/apps/stop-current-app" >/dev/null 2>&1 || true
  sleep 5   # let the goto_sleep shutdown sequence finish
fi

MEDIA_OK=1
ensure_media || MEDIA_OK=0

# Head servo is now free. Enable motors and pre-lift before starting the app,
# so the app sees Reachy already upright and skips its own wake movement.
echo "==> Enabling motors …"
curl -sS --max-time 5 -X POST "${BASE}/api/motors/set_mode/enabled" >/dev/null

echo "==> Lifting head + antennas (5 s) …"
curl -sS --max-time 15 -X POST "${BASE}/api/move/goto" \
  -H "Content-Type: application/json" \
  -d '{"head_pose":{"x":0,"y":0,"z":0,"roll":0,"pitch":0,"yaw":0},"antennas":[-0.1745, 0.1745],"body_yaw":0,"duration":5.0}' >/dev/null
sleep 6

echo "==> Starting conversation app '${APP}' …"
curl -sS --max-time 15 -X POST "${BASE}/api/apps/start-app/${APP}" || true
echo ""
echo "    Waiting for app to initialize (up to 30 s) …"
if wait_app_running; then
  echo "    App is running."
else
  echo "    !! App did not reach 'running' state — check daemon logs."
  echo "       (ssh pollen@\$ROBOT_IP 'journalctl -u reachy-mini-daemon.service -n 50')"
fi

echo "==> Restoring volume to ${VOLUME} …"
curl -sS --max-time 5 -X POST "${BASE}/api/volume/set" \
  -H "Content-Type: application/json" \
  -d "{\"volume\":${VOLUME}}" >/dev/null

# Enable face tracking AFTER the app is fully initialized — the app's own
# startup sequence may reset tracking state, so enabling it too early has no effect.
echo "==> Re-enabling face tracking (so she follows faces while awake) …"
TRACK=$(curl -sS --max-time 5 -X POST "${BASE}/api/media/tracking/enable" \
  -H "Content-Type: application/json" -d '{"weight":1.0}' 2>/dev/null || true)
if echo "$TRACK" | grep -q '"enabled": *true'; then
  # Keep the `reachy follow` / SwiftBar cache honest — wake just turned it on.
  _sd="${REACHY_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/reachy}"; mkdir -p "$_sd"; echo on > "$_sd/reachy-follow.state"
else
  echo "    !! Face tracking not enabled — ${TRACK:-no response}"
  [ "$MEDIA_OK" = "0" ] && echo "       (media never came back; try: reachy media acquire)"
fi

sleep 2
PITCH=$(curl -sS --max-time 5 "${BASE}/api/state/present_head_pose" | \
  python3 -c "import sys,json,math; d=json.load(sys.stdin); print(round(math.degrees(d['pitch']),1))")
MODE=$(curl -sS --max-time 5 "${BASE}/api/motors/status" | python3 -c "import sys,json; print(json.load(sys.stdin).get('mode',''))")
VOL=$(curl -sS --max-time 5 "${BASE}/api/volume/current" | python3 -c "import sys,json; print(json.load(sys.stdin).get('volume',''))")
echo "==> Reachy: pitch=${PITCH}° motors=${MODE} volume=${VOL}%  — ready."
