#!/usr/bin/env bash
[ -f "$HOME/.config/reachy/env" ] && . "$HOME/.config/reachy/env"
# Attract mode worker: watches for new faces via the face-tracking API and
# plays an attention sound when a face first appears. Head auto-tracks via the
# daemon's existing face tracker; this script only adds the audio greeting.
#
# Ctrl-C / SIGTERM to stop. Use reachy-attract-toggle.sh to manage in background.
#
# Usage: ./reachy-attract.sh
#        ATTRACT_SOUND=curious1 COOLDOWN=45 ./reachy-attract.sh
set -euo pipefail

: "${ROBOT_IP:=10.0.0.20}"
: "${ATTRACT_SOUND:=welcoming1}"   # emotion from reachy-mini-emotions-library
: "${COOLDOWN:=30}"                # min seconds between sound triggers
BASE="http://${ROBOT_IP}:8000"
EMOTIONS="pollen-robotics/reachy-mini-emotions-library"

running=1
stop_loop() { running=0; }
trap stop_loop INT TERM

# Make sure face tracking is on (wake script enables it, but be defensive).
curl -sS --max-time 5 -X POST "${BASE}/api/media/tracking/enable" >/dev/null 2>&1 || true

was_detected="false"
last_play=0

echo "attract: watching for faces (sound=${ATTRACT_SOUND}, cooldown=${COOLDOWN}s)"

while [ "$running" = "1" ]; do
  result=$(curl -sS --max-time 3 "${BASE}/api/media/tracking/face" 2>/dev/null || echo "")
  detected=$(echo "$result" | python3 -c "
import sys, json
try:
    d = json.load(sys.stdin)
    print('true' if d.get('face_target', {}).get('detected') else 'false')
except Exception:
    print('false')
" 2>/dev/null || echo "false")

  now=$(date +%s)

  if [ "$detected" = "true" ] && [ "$was_detected" = "false" ]; then
    # New face appeared — play sound if cooldown has passed and nothing is mid-move.
    elapsed=$(( now - last_play ))
    if [ "$elapsed" -ge "$COOLDOWN" ]; then
      busy=$(curl -sS --max-time 4 "${BASE}/api/move/running" 2>/dev/null | \
        python3 -c "import sys,json; print(len(json.load(sys.stdin) or []))" 2>/dev/null || echo 0)
      if [ "$busy" = "0" ]; then
        curl -sS --max-time 8 -X POST \
          "${BASE}/api/move/play/recorded-move-dataset/${EMOTIONS}/${ATTRACT_SOUND}" \
          >/dev/null 2>&1 || true
        last_play=$now
      fi
    fi
  fi

  was_detected="$detected"

  # Poll every ~0.5 s; run sleep in a subshell so SIGTERM exits promptly.
  sleep 0.5 & wait $! 2>/dev/null || true
done
