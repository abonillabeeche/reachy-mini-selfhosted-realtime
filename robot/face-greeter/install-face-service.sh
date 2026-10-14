#!/usr/bin/env bash
# Idempotent installer for the Reachy face service (enroll + identify).
#
# Deploys, on the robot:
#   ~/reachy-face/            face_greeter.py, face_service.py, qdrant_mirror.py,
#                             livecam.py, fetch_models.sh, run-greeter.sh,
#                             models/ (fetched), greetings/*.wav (prompts+shutter)
#   /etc/systemd/system/reachy-face-service.service   (localhost:9080 API)
#   /opt/reachy-custom/tools/{identify_face,enroll_face}.py   (app-venv voice tools)
#
# Run from your Mac (or any control host):
#   ROBOT_IP=10.0.0.154 ./robot/face-greeter/install-face-service.sh
#
# Requires: sshpass, ssh, scp; robot reachable at ROBOT_IP. Reads ROBOT_PASS
# from env or ~/.config/reachy/env (factory default on a fresh unit is 'root').
set -euo pipefail

[ -f "$HOME/.config/reachy/env" ] && . "$HOME/.config/reachy/env"
: "${ROBOT_IP:?set ROBOT_IP (e.g. 10.0.0.154)}"
: "${ROBOT_USER:=pollen}"
: "${ROBOT_PASS:?set ROBOT_PASS (factory default is 'root' on a fresh unit)}"

# Reachability of the Qdrant NodePort from the robot (for the dashboard mirror).
# Comment FACE_QDRANT_ENABLED out in the unit to keep recognition fully local.
: "${QDRANT_URL:=http://10.0.0.12:31089}"

HERE="$(cd "$(dirname "$0")" && pwd)"
REMOTE_FACE="/home/${ROBOT_USER}/reachy-face"
REMOTE_EXTERNAL_TOOLS=/opt/reachy-custom/tools
EXT_TOOLS_DIR="$(cd "${HERE}/../external-tools" && pwd)"

ssh_do() { sshpass -p "${ROBOT_PASS}" ssh -o StrictHostKeyChecking=accept-new "${ROBOT_USER}@${ROBOT_IP}" "$@"; }
scp_to() { sshpass -p "${ROBOT_PASS}" scp -o StrictHostKeyChecking=accept-new "$@" "${ROBOT_USER}@${ROBOT_IP}:/tmp/"; }

echo "==> [1/8] Sanity check SSH + sudo"
ssh_do 'sudo -n true' >/dev/null

echo "==> [2/8] Create ${REMOTE_FACE}"
ssh_do "mkdir -p ${REMOTE_FACE}/greetings"

echo "==> [3/8] Copy face-greeter modules + service unit"
scp_to "${HERE}"/face_greeter.py "${HERE}"/face_service.py "${HERE}"/qdrant_mirror.py \
       "${HERE}"/livecam.py "${HERE}"/fetch_models.sh "${HERE}"/run-greeter.sh \
       "${HERE}"/reachy-face-service.service
ssh_do "mv /tmp/face_greeter.py /tmp/face_service.py /tmp/qdrant_mirror.py \
           /tmp/livecam.py /tmp/fetch_models.sh /tmp/run-greeter.sh \
           /tmp/reachy-face-service.service ${REMOTE_FACE}/ && \
        chmod +x ${REMOTE_FACE}/fetch_models.sh ${REMOTE_FACE}/run-greeter.sh && \
        rm -rf ${REMOTE_FACE}/__pycache__"

echo "==> [4/8] Copy guided-enrollment prompt WAVs"
scp_to "${HERE}"/greetings/*.wav
ssh_do "mv /tmp/*.wav ${REMOTE_FACE}/greetings/ 2>/dev/null || true"

echo "==> [5/8] Fetch YuNet + SFace models (idempotent; ~40MB first time)"
ssh_do "cd ${REMOTE_FACE} && bash fetch_models.sh >/dev/null && echo '  models present'"

echo "==> [6/8] Install external-tools (identify_face, enroll_face)"
scp_to "${EXT_TOOLS_DIR}"/identify_face.py "${EXT_TOOLS_DIR}"/enroll_face.py
ssh_do "sudo mkdir -p ${REMOTE_EXTERNAL_TOOLS} && \
        sudo mv /tmp/identify_face.py /tmp/enroll_face.py ${REMOTE_EXTERNAL_TOOLS}/ && \
        sudo chmod 0644 ${REMOTE_EXTERNAL_TOOLS}/identify_face.py ${REMOTE_EXTERNAL_TOOLS}/enroll_face.py && \
        sudo rm -rf ${REMOTE_EXTERNAL_TOOLS}/__pycache__"

echo "==> [7/8] Install + (re)start systemd unit reachy-face-service"
# Point the unit's Qdrant mirror at the resolved QDRANT_URL before installing.
ssh_do "sudo sed -e 's|QDRANT_URL=.*|QDRANT_URL=${QDRANT_URL}|' \
          ${REMOTE_FACE}/reachy-face-service.service > /tmp/reachy-face-service.service && \
        sudo mv /tmp/reachy-face-service.service /etc/systemd/system/reachy-face-service.service && \
        sudo systemctl daemon-reload && \
        sudo systemctl enable --now reachy-face-service && \
        sudo systemctl restart reachy-face-service"

echo "==> [8/8] Wait for the service, then health check"
ok=""
for _ in $(seq 1 20); do
  h=$(ssh_do "curl -s --max-time 3 http://localhost:9080/healthz" 2>/dev/null || true)
  if echo "$h" | grep -q '"ok"'; then ok="$h"; break; fi
  sleep 2
done
echo "  healthz: ${ok:-<no response yet — check: sudo journalctl -u reachy-face-service -e>}"

echo
echo "Done. The face service is up on the robot at localhost:9080."
echo "To activate the two voice tools in the conversation app (reloads external tools):"
echo "  curl -X POST http://${ROBOT_IP}:8000/api/apps/restart-current-app"
echo "Verify tools loaded:"
echo "  sshpass -p '***' ssh ${ROBOT_USER}@${ROBOT_IP} \\"
echo "    \"sudo journalctl -u reachy-mini-daemon.service --since '30s ago' | grep -Ei 'enroll_face|identify_face|Tools to be used'\""
