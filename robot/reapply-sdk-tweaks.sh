#!/usr/bin/env bash
# Re-apply our head-motion tweaks to the reachy_mini SDK on the robot.
#
# WHY A SEPARATE SCRIPT: these patch files inside the reachy_mini *package*
# (daemon venv + app venv), so EVERY daemon/SDK update (e.g. 1.11 -> 1.15.1,
# 2026-12-01) reinstalls the wheel and silently wipes them -- the head goes back
# to snapping onto faces, swaying hard while talking, and slamming down from the
# +15 deg tracking pitch trim. Run this after each robot software update:
#
#   ./robot/reapply-sdk-tweaks.sh          # then: reachy wake (daemon restart)
#
# Idempotent. install.sh step 8 calls it too. The older conversation-app patches
# (install.sh steps 4-7) live in reachy_mini_conversation_app and survive
# SDK-only updates; the two app fixes at the end of this script are re-applied
# here as well.
set -euo pipefail
[ -f "$HOME/.config/reachy/env" ] && . "$HOME/.config/reachy/env"
: "${ROBOT_IP:?set ROBOT_IP}"
: "${ROBOT_USER:=pollen}"
: "${ROBOT_PASS:?set ROBOT_PASS}"
HERE="$(cd "$(dirname "$0")" && pwd)"
ssh_do() { sshpass -p "${ROBOT_PASS}" ssh -o StrictHostKeyChecking=accept-new "${ROBOT_USER}@${ROBOT_IP}" "$@"; }
scp_to() { sshpass -p "${ROBOT_PASS}" scp -o StrictHostKeyChecking=accept-new "$@" "${ROBOT_USER}@${ROBOT_IP}:/tmp/"; }

ssh_do "echo \"reachy_mini SDK on robot: \$(/venvs/mini_daemon/bin/python -c 'import importlib.metadata as m; print(m.version(\"reachy_mini\"))')\""
# These patch the DAEMON venv (reachy_mini), not the app. Two things:
#  1) face_tracking.py — gentler _AdaptiveCenterFilter (lower alphas, wider
#     dead-zone) so the head eases onto a face instead of snapping ("moves
#     heavily").
#  2) speech_tapper.py — the talking-sway master amplitude now defaults to
#     0.3 (nearly still, was 1.5) AND is live-tunable: it re-reads
#     /opt/reachy-custom/state/sway_master at the start of each spoken reply,
#     so `reachy sway <v>` / the SwiftBar "Head" menu change it with no restart.
#     IMPORTANT: this must be patched in BOTH the daemon venv AND the app venv.
#     Under the LOCAL backend (HF_REALTIME_CONNECTION_MODE=local) the SDK-side
#     wobbler in the *app* venv is the one actually driving the head, so a
#     daemon-only patch is a no-op for the sway the user hears.
#  3) backend/abstract.py — lower the head-tracking easing alpha 0.15 -> 0.06 so
#     face-following eases onto the target instead of snapping ("aggressive").
# All need the daemon + app restart at the end of this script to load.
DAEMON=/venvs/mini_daemon/lib/python3.12/site-packages/reachy_mini
APP_RM=/venvs/apps_venv/lib/python3.12/site-packages/reachy_mini
ssh_do "sudo mkdir -p /opt/reachy-custom/state && \
  sudo chown ${ROBOT_USER}:${ROBOT_USER} /opt/reachy-custom/state && \
  { [ -f /opt/reachy-custom/state/sway_master ] || printf '0.3\n' > /opt/reachy-custom/state/sway_master; } && \
  chmod 0644 /opt/reachy-custom/state/sway_master"
scp_to "${HERE}"/patches/face_tracking-smoothing.patch "${HERE}"/patches/speech_tapper-sway-tunable.patch
ssh_do "cd ${DAEMON}/vision && \
  sudo patch -p0 -N --dry-run < /tmp/face_tracking-smoothing.patch >/dev/null 2>&1 && \
  sudo patch -p0 -N < /tmp/face_tracking-smoothing.patch || \
  echo '(face_tracking patch already applied or file changed — skipping)'"
# speech_tapper: patch the daemon copy AND the app copy (see note 2 above).
for _mdir in "${DAEMON}/motion" "${APP_RM}/motion"; do
  ssh_do "cd ${_mdir} && \
    sudo patch -p0 -N --dry-run < /tmp/speech_tapper-sway-tunable.patch >/dev/null 2>&1 && \
    sudo patch -p0 -N < /tmp/speech_tapper-sway-tunable.patch || \
    echo '(speech_tapper patch already applied or file changed in ${_mdir} — skipping)'"
done
# tracking easing alpha (idempotent sed; only the tracking knob, not other 0.15s).
ssh_do "sudo sed -i 's/self\._tracking_alpha = 0\.15/self._tracking_alpha = 0.06/' \
  ${DAEMON}/daemon/backend/abstract.py && \
  grep -q 'self._tracking_alpha = 0.06' ${DAEMON}/daemon/backend/abstract.py && \
  echo 'tracking_alpha set to 0.06' || echo '(tracking_alpha already tuned or line changed)'"
# SDK >=1.11.0 adds a fixed +15 deg downward pitch trim to every tracking target
# (_TRACKING_PITCH_TRIM_RAD, upstream #1399). On our desk setup that pushes the aim
# out of the IK workspace ("Collision detected or head pose not achievable"), the
# face drops out of frame, tracking recenters after 2 s and re-acquires -> the head
# repeatedly slams to the bottom. Zero it (no-op on SDKs without the constant).
ssh_do "sudo sed -i 's/^_TRACKING_PITCH_TRIM_RAD = float(np\.radians(15\.0))/_TRACKING_PITCH_TRIM_RAD = float(np.radians(0.0))/' \
  ${DAEMON}/daemon/backend/abstract.py && \
  { grep -q '^_TRACKING_PITCH_TRIM_RAD = float(np.radians(0.0))' ${DAEMON}/daemon/backend/abstract.py && \
    echo 'tracking pitch trim set to 0'; } || echo '(no tracking pitch trim in this SDK, or line changed)'"
# Conversation-app fixes (app venv, reachy_mini_conversation_app). Kept here so
# they come back after an app update too, not only on a fresh install.sh:
#  4) tools/idle_do_nothing.py -- needs_response = False. Otherwise a
#     model-initiated idle_do_nothing requests a new response, the model calls
#     idle_do_nothing again, and the loop (2,328 rounds on 2026-12-09) fills the
#     s2s context until every reply fails with ContextWindowExceeded.
#  5) console.py -- POST :7860/api/echo_mute?seconds=N extends the mic echo
#     gate. The garage announcer calls it before /api/media/play_sound, whose
#     audio otherwise bypasses the gate and gets transcribed as user speech.
# Both need a conversation-app restart (reachy wake / daemon restart) to load.
CONV=/venvs/apps_venv/lib/python3.12/site-packages/reachy_mini_conversation_app
scp_to "${HERE}"/patches/idle_do_nothing-no-response.patch "${HERE}"/patches/console-echo-mute-endpoint.patch
ssh_do "cd ${CONV}/tools && \
  sudo patch -p0 -N --dry-run < /tmp/idle_do_nothing-no-response.patch >/dev/null 2>&1 && \
  sudo patch -p0 -N < /tmp/idle_do_nothing-no-response.patch || \
  echo '(idle_do_nothing patch already applied or file changed — skipping)'"
ssh_do "cd ${CONV} && \
  sudo patch -p0 -N --dry-run < /tmp/console-echo-mute-endpoint.patch >/dev/null 2>&1 && \
  sudo patch -p0 -N < /tmp/console-echo-mute-endpoint.patch || \
  echo '(console echo_mute patch already applied or file changed — skipping)'"
ssh_do "sudo rm -f ${CONV}/tools/__pycache__/idle_do_nothing*.pyc ${CONV}/__pycache__/console*.pyc"
ssh_do "sudo rm -f ${DAEMON}/vision/__pycache__/face_tracking*.pyc \
  ${DAEMON}/motion/__pycache__/speech_tapper*.pyc \
  ${APP_RM}/motion/__pycache__/speech_tapper*.pyc \
  ${DAEMON}/daemon/backend/__pycache__/abstract*.pyc"
