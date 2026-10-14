#!/usr/bin/env bash
# Idempotent installer for the robot-side pieces.
#
# Run from your Mac (or any control host):
#   NODE_IP=10.0.0.10 ROBOT_IP=10.0.0.20 PROFILE=my-profile ./robot/install.sh
#
# Requires: sshpass, ssh; robot reachable at ROBOT_IP with default SSH
# credentials `pollen`/`root` unless you override ROBOT_USER/ROBOT_PASS.
set -euo pipefail

: "${ROBOT_IP:?set ROBOT_IP (e.g. 10.0.0.20)}"
: "${NODE_IP:?set NODE_IP (LAN IP of the GPU node running s2s + Ollama)}"
: "${ROBOT_USER:=pollen}"
# No baked-in password. Set ROBOT_PASS in your env (or ~/.config/reachy/env).
# Pollen's FACTORY DEFAULT on a fresh Reachy Mini Wireless is "root" — change it.
[ -f "$HOME/.config/reachy/env" ] && . "$HOME/.config/reachy/env"
: "${ROBOT_PASS:?set ROBOT_PASS (factory default is 'root' on a fresh unit — then change it)}"
: "${PROFILE:=my-profile}"

HERE="$(cd "$(dirname "$0")" && pwd)"
REMOTE_PROFILES=/venvs/apps_venv/lib/python3.12/site-packages/reachy_talk_data/profiles
REMOTE_APP=/venvs/apps_venv/lib/python3.12/site-packages/reachy_mini_conversation_app
REMOTE_EXTERNAL_TOOLS=/opt/reachy-custom/tools

ssh_do() { sshpass -p "${ROBOT_PASS}" ssh -o StrictHostKeyChecking=accept-new "${ROBOT_USER}@${ROBOT_IP}" "$@"; }
scp_to() { sshpass -p "${ROBOT_PASS}" scp -o StrictHostKeyChecking=accept-new "$@" "${ROBOT_USER}@${ROBOT_IP}:/tmp/"; }

echo "==> [1/11] Sanity check SSH + sudo"
ssh_do 'sudo -n true' >/dev/null

echo "==> [2/11] Install profile '${PROFILE}'"
# NOTE: app >=1.0.0 no longer loads per-profile .py tool files from this
# directory at all (see docs/09-infrastructure-and-runbook.md, "Custom tools
# still inert") -- lower_antennas.py/raise_antennas.py/wiggle_antennas.py get
# copied here for reference but won't actually be picked up until ported to
# REACHY_MINI_EXTERNAL_TOOLS_DIRECTORY like camera_vlm.py was (step 3 below).
scp_to "${HERE}"/profile-example/*.txt "${HERE}"/tools/*.py
ssh_do "sudo mkdir -p ${REMOTE_PROFILES}/${PROFILE} && \
  sudo mv /tmp/instructions.txt /tmp/greeting.txt /tmp/tools.txt \
          /tmp/lower_antennas.py /tmp/raise_antennas.py /tmp/wiggle_antennas.py \
          ${REMOTE_PROFILES}/${PROFILE}/ && \
  sudo chmod 0644 ${REMOTE_PROFILES}/${PROFILE}/* && \
  sudo rm -rf ${REMOTE_PROFILES}/${PROFILE}/__pycache__"

echo "==> [3/11] Install external tools (camera_vlm) to ${REMOTE_EXTERNAL_TOOLS}"
# Global tools directory read via REACHY_MINI_EXTERNAL_TOOLS_DIRECTORY (set in
# the systemd drop-in below) -- app >=1.0.0's actual extension mechanism, one
# level up from the (currently inert) per-profile .py files above. camera_vlm
# sends frames to a separate vision model instead of the built-in `camera`
# tool, since the self-hosted text LLM isn't vision-capable; set
# REACHY_VLM_BASE_URL/REACHY_VLM_MODEL once you have one deployed.
scp_to "${HERE}"/external-tools/*.py
ssh_do "mkdir -p ${REMOTE_EXTERNAL_TOOLS} && \
  mv /tmp/camera_vlm.py ${REMOTE_EXTERNAL_TOOLS}/ && \
  rm -rf ${REMOTE_EXTERNAL_TOOLS}/__pycache__"

# Shutter sound played by camera_vlm.py at capture (audible "picture taken" cue).
# Committed pre-generated (robot/sounds/shutter.wav, a CC0 analog camera clip);
# regenerate with `bash robot/sounds/fetch_shutter.sh` if you want to tweak it.
scp_to "${HERE}"/sounds/shutter.wav
ssh_do "sudo mkdir -p /opt/reachy-custom/sounds && sudo mv /tmp/shutter.wav /opt/reachy-custom/sounds/ && sudo chmod 0644 /opt/reachy-custom/sounds/shutter.wav"

# Canned "Let me take a look!" clip the vision router plays after the shutter,
# covering the camera+VLM round-trip. It's a FIXED clip on purpose: the s2s
# backend ignores per-response instruction overrides, so an LLM-spoken filler
# fabricated a full wrong visual answer before the real VLM result was back.
# Regenerate/retune with `bash robot/sounds/make_vision_filler.sh` (macOS `say`).
scp_to "${HERE}"/sounds/vision-filler.wav
ssh_do "sudo mv /tmp/vision-filler.wav /opt/reachy-custom/sounds/ && sudo chmod 0644 /opt/reachy-custom/sounds/vision-filler.wav"

echo "==> [4/11] Apply app_lifecycle slow-wake patch"
scp_to "${HERE}"/patches/app_lifecycle-slow-wake.patch
ssh_do "cd ${REMOTE_APP} && \
  sudo patch -p0 -N --dry-run < /tmp/app_lifecycle-slow-wake.patch >/dev/null 2>&1 && \
  sudo patch -p0 -N < /tmp/app_lifecycle-slow-wake.patch || \
  echo '(patch already applied or file changed — skipping; re-check manually)'"
ssh_do "sudo rm -f ${REMOTE_APP}/__pycache__/app_lifecycle*.pyc"

echo "==> [5/11] Apply Kokoro-voice-allowlist patch (config.py)"
# App >=1.0.0's HF_AVAILABLE_VOICES only lists Qwen3-TTS speaker names; our
# self-hosted s2s backend uses Kokoro. Without this, the app substitutes an
# unsupported voice into the session, and Kokoro raises EntryNotFoundError
# trying to load it (silent — no spoken reply, just a logged error).
scp_to "${HERE}"/patches/config-kokoro-voices.patch
ssh_do "cd ${REMOTE_APP} && \
  sudo patch -p0 -N --dry-run < /tmp/config-kokoro-voices.patch >/dev/null 2>&1 && \
  sudo patch -p0 -N < /tmp/config-kokoro-voices.patch || \
  echo '(patch already applied or file changed — skipping; re-check manually)'"
ssh_do "sudo rm -f ${REMOTE_APP}/__pycache__/config*.pyc"

echo "==> [6/11] Apply mic echo-suppression patch (huggingface_realtime.py)"
# The app forwards every mic frame to the realtime server unconditionally —
# no client-side echo suppression. Fine with the built-in speaker (paired
# AEC), but this repo routes TTS through an external speaker with no echo
# cancellation, so her own voice bleeding into the mic reads as a user
# interruption and cuts her off mid-reply. This patch drops mic frames while
# she's speaking, then reopens the mic only after (queued audio duration for
# that reply + a small fixed hardware-latency buffer, _MIC_MUTE_HW_LATENCY_S,
# currently 2.0s) — audio is generated far faster than it plays back, so a
# flat post-reply delay isn't enough for long replies; sizing it to the
# reply's actual duration is. If she still self-interrupts, the speaker's
# real output latency is probably higher than the buffer accounts for
# (increase it); if she's slow to start listening again, decrease it.
scp_to "${HERE}"/patches/huggingface_realtime-mic-echo-gate.patch
ssh_do "cd ${REMOTE_APP} && \
  sudo patch -p0 -N --dry-run < /tmp/huggingface_realtime-mic-echo-gate.patch >/dev/null 2>&1 && \
  sudo patch -p0 -N < /tmp/huggingface_realtime-mic-echo-gate.patch || \
  echo '(patch already applied or file changed — skipping; re-check manually)'"
ssh_do "sudo rm -f ${REMOTE_APP}/__pycache__/huggingface_realtime*.pyc"

echo "==> [7/11] Apply deterministic vision-router patch (huggingface_realtime.py)"
# The fast 7B text LLM calls camera_vlm only ~1/3 of the time when asked a
# visual question ("how do I look?", "what am I wearing?") — the rest of the
# time it fabricates a visual answer (says "blue shirt" when it's white) or
# leaks the raw tool call as spoken text. This patch adds a robot-side router:
# when REACHY_VISION_ROUTER=1, a user transcript matching visual intent forces
# a camera_vlm tool call regardless of the LLM's decision — it cancels the
# speculative auto-response, injects a function_call, runs the tool, and lets
# the normal path feed the real VLM result back for a grounded spoken reply.
# Default-OFF: the env flag is set in the systemd drop-in (step 8). Requires
# camera_vlm (step 3) and its REACHY_VLM_* config to be present.
scp_to "${HERE}"/patches/huggingface_realtime-vision-router.patch
ssh_do "cd ${REMOTE_APP} && \
  sudo patch -p0 -N --dry-run < /tmp/huggingface_realtime-vision-router.patch >/dev/null 2>&1 && \
  sudo patch -p0 -N < /tmp/huggingface_realtime-vision-router.patch || \
  echo '(patch already applied or file changed — skipping; re-check manually)'"
ssh_do "sudo rm -f ${REMOTE_APP}/__pycache__/huggingface_realtime*.pyc"

# Enroll router (idempotent post-processor). "enroll me, I'm <name>" must be
# force-routed to enroll_face — otherwise the fast 7B narrates the capture in
# text and that narration self-echoes into the vision router as a camera_vlm
# turn, so enrollment never runs and nothing is saved. Layered as a script (not
# a diff) so it survives the identify router also being a live edit; it skips
# gracefully if the identify router anchor isn't present. See docs/11.
scp_to "${HERE}"/patches/add-enroll-router.py
ssh_do "sudo /venvs/apps_venv/bin/python /tmp/add-enroll-router.py ${REMOTE_APP}/huggingface_realtime.py && \
  sudo /venvs/apps_venv/bin/python -m py_compile ${REMOTE_APP}/huggingface_realtime.py"
# Router dedupe fix (idempotent). A fast LLM commits its own duplicate of the
# forced tool call before the router can cancel it; the dropped duplicate then
# never gets an output and s2s rejects the grounded reply with
# function_call_output_pending (forced turn -> silence). Answers those calls
# with the forced result on that error, then retries the reply.
scp_to "${HERE}"/patches/fix-router-dropped-call-pending.py
ssh_do "sudo /venvs/apps_venv/bin/python /tmp/fix-router-dropped-call-pending.py ${REMOTE_APP}/huggingface_realtime.py && \
  sudo /venvs/apps_venv/bin/python -m py_compile ${REMOTE_APP}/huggingface_realtime.py"
ssh_do "sudo rm -f ${REMOTE_APP}/__pycache__/huggingface_realtime*.pyc"

echo "==> [8/11] Apply daemon head-motion tuning patches (tracking smoothing + live sway)"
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
ssh_do "sudo rm -f ${DAEMON}/vision/__pycache__/face_tracking*.pyc \
  ${DAEMON}/motion/__pycache__/speech_tapper*.pyc \
  ${APP_RM}/motion/__pycache__/speech_tapper*.pyc \
  ${DAEMON}/daemon/backend/__pycache__/abstract*.pyc"

echo "==> [9/11] Install systemd drop-in"
scp_to "${HERE}"/systemd/hf-realtime.conf.template
ssh_do "sudo mkdir -p /etc/systemd/system/reachy-mini-daemon.service.d && \
  sudo sed -e 's|__NODE_IP__|${NODE_IP}|g' -e 's|REACHY_MINI_CUSTOM_PROFILE=my-profile|REACHY_MINI_CUSTOM_PROFILE=${PROFILE}|' \
    /tmp/hf-realtime.conf.template > /tmp/hf-realtime.conf && \
  sudo mv /tmp/hf-realtime.conf /etc/systemd/system/reachy-mini-daemon.service.d/hf-realtime.conf && \
  sudo systemctl daemon-reload"

echo "==> [10/11] Sync app's own .env to match (see systemd template note: not actually read in practice, kept for parity)"
ssh_do "cat <<EOF | sudo tee ${REMOTE_APP}/.env >/dev/null
HF_REALTIME_CONNECTION_MODE=local
HF_REALTIME_WS_URL=ws://${NODE_IP}:31765/v1/realtime
REACHY_MINI_CUSTOM_PROFILE=${PROFILE}
REACHY_MINI_EXTERNAL_TOOLS_DIRECTORY=${REMOTE_EXTERNAL_TOOLS}
EOF"

echo "==> [11/11] Install external-DAC audio routing (~/.asoundrc), if the DAC is present"
# The external USB DAC shows up as ALSA card id "Audio_1". Only install the
# custom routing when that card exists — otherwise leave the stock built-in
# speaker config alone. The file is index-independent (cards by name) and carries
# a guard comment so the daemon's startup check never regenerates it back to the
# built-in speaker. See robot/asoundrc for the full explanation.
if ssh_do "aplay -l 2>/dev/null | grep -q 'Audio_1'"; then
  scp_to "${HERE}"/asoundrc
  ssh_do "cp -n ~/.asoundrc ~/.asoundrc.orig 2>/dev/null || true; mv /tmp/asoundrc ~/.asoundrc && \
    /venvs/mini_daemon/bin/python -c 'from reachy_mini.media.audio_utils import check_reachymini_asoundrc as c; print(\"  asoundrc check passes:\", c())' 2>/dev/null || true"
else
  echo "  (no external DAC 'Audio_1' detected — skipping; audio stays on the built-in speaker)"
fi

echo
echo "Done. To activate (a plain app restart is NOT enough -- see systemd template note):"
echo "  sudo systemctl restart reachy-mini-daemon.service"
echo "  curl -X POST http://${ROBOT_IP}:8000/api/apps/start-app/reachy_mini_conversation_app"
echo
echo "Verify with:"
echo "  sudo journalctl -u reachy-mini-daemon.service --since '20s ago' -f | grep -E 'profile=|voice=|Tools to be used in conversation'"
