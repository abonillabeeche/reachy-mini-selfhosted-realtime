# Face greeter (WIP — disabled by default)

Recognize familiar faces from Reachy's camera and greet them by name. Runs on
the robot in the daemon venv (which has `cv2` + `onnxruntime`). Uses OpenCV's
built-in **YuNet** (detection) + **SFace** (recognition) — no `insightface`/`dlib`.

**Status:** functional but **not enabled**. On the Raspberry Pi CM4 the
recognition inference competes with the daemon's motor/face-tracking loops, so
greeting timing is slow/inconsistent when run at low priority (and it lags
tracking when run at normal priority). Kept here for a future, more efficient
integration (see "Better paths" below). Face *tracking* (Reachy following a
face) is a separate daemon feature and is unaffected.

## Files
- `face_greeter.py` — recognition engine + CLI (`enroll` / `identify` / `list` from image files)
- `livecam.py` — live camera helper (`capture` / `enroll-live` / `identify-live` / `watch`); reads frames via `MediaManager(LOCAL)` (shared-memory IPC, second consumer alongside the app)
- `fetch_models.sh` — downloads the YuNet + SFace ONNX models into `models/`
- `run-greeter.sh` — service launcher: waits for the daemon, re-uploads greeting WAVs, sets thresholds, runs the watcher
- `reachy-face-greeter.service` — systemd unit (SCHED_IDLE priority)

Runtime state lives on the robot under `~/reachy-face/` (models, `known_faces.npz`, `greetings/*.wav`).

## Install / enable
```bash
# on the robot (pollen@<ROBOT_IP>)
mkdir -p ~/reachy-face && cd ~/reachy-face
# copy this dir's files here, then:
bash fetch_models.sh
/venvs/mini_daemon/bin/python livecam.py enroll-live <Name>      # learn a face
# drop a greet_<Name>.wav in ~/reachy-face/greetings/ (e.g. via mac/say-reachy.sh)
sudo cp reachy-face-greeter.service /etc/systemd/system/
sudo systemctl enable --now reachy-face-greeter        # start + auto-start on boot
sudo systemctl disable --now reachy-face-greeter       # stop + disable
```

Tuning knobs (env in `run-greeter.sh`): `FACE_MATCH_THRESHOLD` (0.6),
`GREET_MIN_FRAMES` (3), `GREET_MIN_FACE_W` (26 on the downscaled frame),
`DET_WIDTH` (960), `GREET_CADENCE` (0.8s), `GREET_COOLDOWN` (60s). Greetings
are gated by `/api/move/running` so they never interrupt a playing move/sing.

## Better paths (future)
- **In-app:** run recognition inside the conversation app, reusing the frames
  it already decodes (no second camera pipeline ≈ half the load) and greet in
  her own LLM voice. Needs `opencv-python-headless` in `apps_venv`.
- **Offload:** send occasional frames to the GPU node for recognition; near-zero
  load on the Pi; trigger the greeting back over REST.

## Voice enroll + identify ("Hey Reachy, enroll me!" / "who am I?")

Adds two conversational abilities on top of the recognition engine, keeping cv2
out of the app venv:

- `face_service.py` — a tiny stdlib HTTP API (localhost:9080) in the **daemon
  venv**. Holds one `FaceGreeter` + `MediaManager(LOCAL)` (2nd camera consumer,
  like `livecam.py`). Endpoints: `POST /identify`, `POST /enroll {name}`,
  `GET /healthz`. Guided enrollment speaks canned WAV prompts via the daemon
  (`/api/media/play_sound`) and runs a **3-2-1 countdown + settle** before each
  shutter (the robot nudges its head while audio plays, so we let it stop first),
  capturing front/left/right poses. Both enroll (per pose) and identify play the
  same **shutter.wav** "picture taken" cue as `camera_vlm` at the capture instant. On enroll it stores to `known_faces.npz`
  **and** best-effort mirrors to Qdrant (`qdrant_mirror.py`).
- `../external-tools/{identify_face,enroll_face}.py` — thin **app-venv** Tools
  (httpx only) the conversational LLM calls; they just hit the local service.
  `identify_face` → "who am I / hi Reachy" → greet by name. `enroll_face(name)`
  → learn a new face (asks for the name if not given).
- `qdrant_mirror.py` — stdlib/REST mirror to Qdrant (see `dgx-spark/qdrant/`).
  Off unless `FACE_QDRANT_ENABLED=1` + `QDRANT_URL` set; never breaks the local
  path if the cluster is unreachable. Authoritative store stays `known_faces.npz`.
- `make-enroll-prompts.sh` — (re)render the guided-prompt WAVs into `greetings/`
  (run on the Mac; committed WAVs already work). Asset generator only — manual
  enrollment itself is now a SwiftBar item / `reachy enroll`, not this script.
- `reachy-face-service.service` — systemd unit for `face_service.py`.
- `install-face-service.sh` — one-shot idempotent installer (Mac → robot over
  SSH, mirrors `robot/install.sh` conventions).

### Install (one command, from the Mac)
```bash
ROBOT_IP=<robot-ip> ./robot/face-greeter/install-face-service.sh
```
This copies the modules + prompt WAVs, fetches the YuNet/SFace models, installs
+ starts `reachy-face-service` (health-checks `localhost:9080/healthz`), and
drops `identify_face.py` / `enroll_face.py` into `/opt/reachy-custom/tools`.

**Then activate the two voice tools** — external tools only load if their names
are in the active profile's `default_tools` (the TOML block at the top of
`reachy_talk_data/profiles/<profile>/profile.md`, same place as `camera_vlm`).
Add `"identify_face"` and `"enroll_face"` there, then reload the app:
```bash
curl -X POST http://<robot-ip>:8000/api/apps/restart-current-app
# verify: journalctl -u reachy-mini-daemon --since '30s ago' | grep 'Tools to be used'
```
Merely dropping the files in the tools dir is NOT enough — a tool absent from
`default_tools` is never requested, so it silently won't appear (only `camera`/
`camera_vlm` did before this change).

### Manual enrollment (SwiftBar / CLI)
Replaces the old `livecam.py enroll-live` step:
- SwiftBar menu → **🙂 Enroll a face…** (prompts for a name, then Reachy runs the
  guided front/left/right capture with the 3-2-1 countdown).
- **👤 Who is this? (test)** → one-shot identify, result in a dialog.
- Or from a terminal: `reachy enroll <name>` / `reachy identify`.
Both drive the robot's face service over SSH (`localhost:9080`).

### Optional: deterministic voice routing
By default the LLM calls the tools directly (these intents — "enroll me",
"who am I" — are explicit enough that the 7B calls them reliably, unlike the
ambiguous visual queries that need the vision router). For fully deterministic
routing, extend `../patches/huggingface_realtime-vision-router.patch`: add
`_FACE_ENROLL_INTENT_RE` / `_FACE_IDENTIFY_INTENT_RE` and generalize
`_route_vision_turn` to force the matching tool (same debounce/suppression
guards). Left as a follow-up so the live conversation loop isn't touched until
the tool-calling path is validated on the robot.
