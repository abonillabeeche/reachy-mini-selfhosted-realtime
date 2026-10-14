#!/usr/bin/env bash
[ -f "$HOME/.config/reachy/env" ] && . "$HOME/.config/reachy/env"
# Launch the Reachy Mini Control desktop app cleanly:
#   - Stop any active `reachy listen` session (frees our SSH grab of the mic)
#   - Release the daemon's media (so the app's WebRTC can grab mic+cam)
#   - Open the app
#   - Hand media back to the daemon once the app quits
#
# That last step matters: the daemon never re-acquires on its own, so without it
# Reachy stays blind and deaf long after the Control app is gone — the
# conversation app reports "running" but has no camera, no mic and no :8443
# WebRTC server, and a later `reachy wake` comes up without face tracking.
#
# Usage: reachy-open-control [--no-release]
set -euo pipefail

: "${ROBOT_IP:=10.0.0.20}"
BASE="http://${ROBOT_IP}:8000"

# 1. If our listen toggle is running, stop it — it holds Reachy's mic over SSH.
if [ -x "${HOME}/bin/reachy-listen-toggle" ] && "${HOME}/bin/reachy-listen-toggle" status | grep -q on; then
  echo "==> Stopping listen session so the app can take the mic…"
  "${HOME}/bin/reachy-listen-toggle" stop
  sleep 1
fi

# 2. Ask the daemon to release its media pipeline (audio in particular).
if [ "${1:-}" != "--no-release" ]; then
  echo "==> Releasing daemon media…"
  curl -sS --max-time 6 -X POST "${BASE}/api/media/release" >/dev/null || true
  sleep 1
fi

# 3. Launch the desktop app.
echo "==> Opening Reachy Mini Control…"
open -a "Reachy Mini Control"

# 4. Watch for the app quitting and give the daemon its media back. Detached, so
#    it outlives this script (SwiftBar reaps the menu action the moment it
#    returns). The startup grace period matters: checking for the process before
#    it exists would fire the re-acquire immediately and steal the camera back
#    from under the app. If the app never launches at all, the grace period
#    expires and we re-acquire anyway — media must not be left released.
#
#    Liveness is checked two ways because the bundle's Mach-O entry point ships
#    next to a `uv-trampoline`: `pgrep` on the binary name, plus LaunchServices
#    (`lsappinfo`, authoritative for a GUI .app, always exits 0 so test output)
#    in case the long-lived process isn't the one named `reachy-mini-control`.
if [ "${1:-}" != "--no-release" ]; then
  nohup /bin/bash -c "
    ctl_running() {
      pgrep -x reachy-mini-control >/dev/null && return 0
      [ -n \"\$(lsappinfo find name='Reachy Mini Control' 2>/dev/null)\" ]
    }
    for _ in \$(seq 1 30); do ctl_running && break; sleep 1; done
    while ctl_running; do sleep 5; done
    sleep 2   # let the app's WebRTC teardown finish before we grab the devices
    for _ in 1 2 3; do
      curl -sS --max-time 15 -X POST '${BASE}/api/media/acquire' >/dev/null 2>&1 || true
      sleep 2
      curl -sS --max-time 5 '${BASE}/api/media/status' 2>/dev/null \
        | grep -q '\"available\": *true' && break
    done
  " >/dev/null 2>&1 &
  disown 2>/dev/null || true
  echo "    (media will be handed back to the daemon when you quit the app)"
fi
