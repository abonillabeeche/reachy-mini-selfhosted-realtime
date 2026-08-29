# Infrastructure, current state & runbook

Single source of truth for **all the nodes**, how they connect, what state things
are in, what changed, and how to recover. Read this first in any new session —
but verify live state before trusting it (`/api/daemon/status`, `journalctl`,
`pip show`); this doc drifts out of date faster than the project moves.

_Last updated: 2026-08-29._

## Nodes / inventory

| Host | IP | Role | Access |
|---|---|---|---|
| **reachy-mini** (robot) | `10.0.0.154` | Reachy Mini Wireless (Raspberry Pi CM4). Runs `reachy-mini-daemon` (REST `:8000`, motors, media/WebRTC `:8443`, camera, IMU, face tracking) + the conversation app. | SSH `pollen` / `root` (Pollen default). Host alias `reachy-mini-ptt` in `~/.ssh/config`. |
| **nvidia-dgx-orin cluster** | `agx-orin-1` `10.0.0.13`, `agx-orin-2` `10.0.0.10`, `jetson` `10.0.0.14`, `nvidia-spark-1` `10.0.0.12`, `nvidia-spark-2` `10.0.0.9` | Rancher-managed multi-node RKE2 cluster (**not** the single-node RKE2 this doc used to describe — see "What changed" below). `reachy-s2s` runs on the two `node.class=agx` nodes; `vllm` (the LLM) runs split across the two `nvidia-spark` nodes. | Kubeconfig `~/claude/nvidia-dgx-orin-kubeconfig.yaml` on the Mac — `export KUBECONFIG=...` then plain `kubectl`. SSH to individual nodes if needed (`abonilla@<ip>`). |
| **Mac** (control) | — | The `reachy` CLI (`~/bin/reachy`), SwiftBar widget, Hammerspoon push-to-talk, this repo. | Config in `~/.config/reachy/env` (`ROBOT_IP`, `ROBOT_USER`, `ROBOT_PASS`). |

> The Mac's `kubectl` context `local` is a **separate Rancher management cluster** (cattle-* namespaces) — not `nvidia-dgx-orin`. Always `export KUBECONFIG=~/claude/nvidia-dgx-orin-kubeconfig.yaml` before touching s2s/vLLM.

## How the pieces connect
```
Reachy (10.0.0.154)  ── ws://10.0.0.12:31765/v1/realtime ──►  reachy-s2s pod (agx nodes, nvidia-dgx-orin cluster)
  conversation app                                              STT (Parakeet TDT) + Smart Turn v3.2
  profile=upbeat, voice=af_heart (Kokoro)                       → LLM (vLLM, chat-completions) → TTS (Kokoro af_heart)
  audio out ── external USB DAC (ALSA card Audio_1 / reachymini_audio_sink)
                                                               LLM_BASE_URL ── http://10.0.0.12:30800/v1 ──►
                                                                 vLLM qwen3-next-80b (nvidia-spark-1/2, tensor-parallel)
```
Camera-VLM tool is currently inert (see "What changed" below) — not wired into this path.

## Current software state (as of last update)
- **Robot:** `reachy_mini` SDK/daemon **1.10.0**; conversation app **1.0.1**. Active profile **upbeat**, voice **af_heart** (Kokoro, via a config.py allowlist patch — see below). Voice is set in `startup_settings.json`.
- **GPU/LLM cluster:** re-platformed to a Rancher-managed multi-node RKE2 cluster (`nvidia-dgx-orin`) — see kubeconfig above. `reachy-s2s` and `vLLM` are both live and working (fixed 2026-08-29, see below). LLM is `qwen3-next-80b` (Qwen3-Next-80B-A3B-Instruct-FP8) served by vLLM at `http://10.0.0.12:30800/v1`, aliased as both `qwen3-next-80b` and `qwen2.5-72b` (`--served-model-name`).
- **Live conversation works end-to-end**: mic → Parakeet STT → vLLM → Kokoro TTS → speaker, confirmed with real turns and measured latency (~3.3–3.5s from end-of-speech to full audio ready: ~150–600ms STT/turn-detection, ~1.2–1.3s LLM first chunk, ~1.3–1.5s remaining text + TTS).
- **Face tracking:** enabled (she follows faces) — must be manually re-enabled (`POST /api/media/tracking/enable`) if the app/daemon was bounced outside of `reachy wake`. **Face greeter:** built but **disabled** (see `robot/face-greeter/`).
- **Push-to-talk (SwiftBar "Talk 4s", Hammerspoon, "Mic OFF — tap to talk") all confirmed working** after fixing a PATH bug (see below).

## What changed 2026-08-28/29
- **FW/SDK 1.9.0→1.10.0, conversation app rolled forward to 1.0.1.** App 1.0.x replaced the old sidecar profile format (`instructions.txt`/`tools.txt`/`greeting.txt`) with a single `profile.md` (TOML front matter + instructions body); profiles placed directly under the packaged `reachy_talk_data/profiles/<name>/` are **not** auto-migrated (only ones under `user_personalities/` are), so `upbeat`/`suse` broke on upgrade with `Profile 'X' has no profile.md` and the conversation app backend never started — **this is why she wasn't moving.** Fixed by generating `profile.md` for `upbeat` and `suse` from their existing sidecar files (via the app's own `profile_store.write_profile()`; backups on the robot as `~/{upbeat,suse}-profile-backup-pre-profilemd-20260828`).
- **Custom tools (camera-VLM override, antenna wiggle/raise/lower, mute/unmute, web_search) are still inert** — the new app no longer auto-loads `.py` tool files sitting in a profile's own directory; they must live in a `REACHY_MINI_EXTERNAL_TOOLS_DIRECTORY` and be Tool subclasses (the existing files on the robot already use the new `Tool`/`ToolDependencies` API, so this is plumbing, not a rewrite). Also, `camera` is now a **built-in** tool name and can't be silently overridden — the custom VLM-relay camera tool will need renaming (e.g. `camera_vlm`) to coexist. Not yet done.
- **`reachy-s2s` was completely broken (`CrashLoopBackOff`, then stuck forever) and is now fixed** — five stacked bugs found and resolved; full details and the reasoning in `k8s/reachy-s2s-live/README.md`. Summary: dead pip index causing multi-hour hangs, a Linux-unconditional dependency (`faster-qwen3-tts[ggml]`) with no compatible wheel for this glibc, a `transformers` version gate incompatible with this Jetson's torch build, the pinned git commit's CLI renaming (`serve` subcommand, `chat-completions` backend), and a `livenessProbe` too tight for the from-scratch bootstrap (replaced with a 60-min `startupProbe`).
- **Kokoro voice `af_heart` was being rejected by the app** (its voice allowlist only lists Qwen3-TTS speaker names) and silently substituted with an unsupported voice, causing TTS to fail with no spoken reply. Fixed with `robot/patches/config-kokoro-voices.patch`.
- **Self-interruption / cutting herself off mid-reply** — the conversation app forwards every mic frame to the realtime server unconditionally, with zero echo suppression. Fine with the daemon's built-in AEC (paired to the internal speaker), but this repo routes TTS through an external USB DAC/speaker with no echo cancellation, so her own voice bleeding into the mic reads as a user interruption. Fixed with `robot/patches/huggingface_realtime-mic-echo-gate.patch` — drops mic frames while she's speaking, plus a tail buffer (`_MIC_MUTE_TAIL_S`, currently 6.0s, tune if needed) after each response to cover the external speaker's output latency (~1.5s observed).
- **SwiftBar / Hammerspoon controls (mic, volume, profile, Talk countdown) were silently failing** — both are GUI apps launched outside a login shell, so they only see the bare system `PATH` (no Homebrew), and every SSH-dependent command shells out to `sshpass` by bare name. Fixed by adding Homebrew's bin dirs to `PATH` in `mac/reachy`, `mac/reachy-listen.sh`, `mac/reachy-selftest.sh`, `mac/reachy-see.sh`, `mac/swiftbar/reachy.10s.sh`, and resolving `sshpass`'s full path in `mac/hammerspoon-push-to-talk.lua`.
- Everything **robot-local** (motion, audio, Happy Mode) confirmed working: `reachy test` → 15/15 PASS.
- **Mac controls** — added `dance/dance-long/waddle/sing/sing-long/emotion/whisper/stayin-alive/kill-bill/stop/happy/test`; removed `reachy song` (real-recording playback) per request. SwiftBar Actions now run **detached** (`nohup … &`) so long ones aren't killed. Also added Attract Mode (`reachy attract`/`mac/reachy-attract*.sh`) — plays a sound on new-face detection.
- **Sleep fix** — `reachy sleep` now disables face tracking + wobbling first (they were overriding `goto_sleep` and keeping her up); `reachy wake` re-enables tracking.
- **Face greeter** — recognition (OpenCV YuNet+SFace) works, but disabled: too heavy alongside the daemon on the CM4. See its README.

## Recovery runbook (common failure → fix)
- **"Backend not running" / motors fail / app can't connect** → daemon backend stopped. `sudo systemctl restart reachy-mini-daemon.service` (not `daemon/start?wake_up=false` — that leaves it `ready=False`). App does **not** auto-start after a daemon restart → `POST /api/apps/start-app/reachy_mini_conversation_app`.
- **Motors enabled but `goto` doesn't move (`ready=False`, `last_alive=None`)** → wedged Dynamixel bus (often from rapid daemon restarts). **Reboot** the robot: `sshpass -p root ssh pollen@10.0.0.154 sudo reboot`. After boot, motion works again.
- **Camera dark / app crashes after `listen`/`see`/`open-control`** → media released; the `:8443` pipeline only runs while media is acquired. `POST /api/media/acquire`.
- **App errors on start: `Profile '…' has no profile.md`** → app ≥1.0.0 running against an old-format profile (`instructions.txt`/`tools.txt`/`greeting.txt`). Custom profiles dropped straight into `reachy_talk_data/profiles/<name>/` are never auto-migrated. Fix: on the robot, in the app's venv, run `python3 -c "from pathlib import Path; from reachy_mini_conversation_app.profile_store import write_profile; d=Path('.../reachy_talk_data/profiles/<name>'); write_profile('<name>', d, (d/'instructions.txt').read_text(), [t for t in (d/'tools.txt').read_text().splitlines() if t.strip()], voice=(d/'voice.txt').read_text().strip() if (d/'voice.txt').is_file() else None, greeting=(d/'greeting.txt').read_text().strip())"` then `POST /api/apps/start-app/reachy_mini_conversation_app` (or `restart-current-app` if one's already running). Tool names in `default_tools` that don't resolve (e.g. old per-profile `.py` tool files — see below) just warn and are skipped, so it's safe to keep them listed while re-wiring. `app: <none>` / stuck retrying with this error in `journalctl -u reachy-mini-daemon.service` is the "she's not moving" symptom.
- **Custom per-profile tools silently missing** (`⚠️ Tool 'X' not found in shared or external tools` in the daemon log) → app ≥1.0.0 no longer loads `.py` files sitting in a profile's own directory. They must be Tool subclasses under `REACHY_MINI_EXTERNAL_TOOLS_DIRECTORY` (env var, set in the systemd drop-in), and `camera` specifically can't be reused as a name — it's now a built-in.
- **Speak/Whisper silent** → `say-reachy.sh` targets `$ROBOT`/`ROBOT_IP`; ensure `~/.config/reachy/env` has the right IP.
- **Audio comes from the built-in speaker after a reboot** → two separate things can cause this:
  1. **Routing reverted (the real culprit, fixed 2026-08-13):** on every startup the daemon (`reachy_mini/daemon/app/main.py`) runs `check_reachymini_asoundrc()`. It detects the internal "Reachy Mini Audio" capture-card index via `arecord -l`, and if that number isn't present as a `card N` token in `~/.asoundrc` it **overwrites** the file via `write_asoundrc_to_home()`, pointing `reachymini_audio_sink` back at the *built-in* speaker. USB card indices shuffle across power cycles (e.g. internal 0↔1), so a file hardcoding `card 0` got clobbered. **Fix:** `~/.asoundrc` now references cards **by name** (`hw:CARD=Audio_1` for the DAC, `hw:CARD=Audio` for the mic) and carries a `daemon-check-guard` comment listing `card 0..4` so the check always passes and never regenerates. Canonical copy: `robot/asoundrc` (installed by `robot/install.sh` step 6). Verify the guard: `ssh pollen@$ROBOT_IP '/venvs/mini_daemon/bin/python -c "from reachy_mini.media.audio_utils import check_reachymini_asoundrc as c; print(c())"'` → must print `True`.
  2. **Volume reset:** the DAC (`Audio_1`) volume can also reset on reboot. Restore with `reachy volume 90`. Verify routing plays out the DAC: `speaker-test -D reachymini_audio_sink -c2 -l1`.
- **Change her voice** → edit `voice` in the app's `startup_settings.json` to a Kokoro voice in the `config.py` allowlist (patched in — see `robot/patches/config-kokoro-voices.patch`; add more names there if you want another Kokoro voice), then `POST /api/apps/restart-current-app`. Heard only in live conversation (not via `reachy say`).
- **She cuts herself off mid-reply / self-interrupts** → mic echo bleeding back from the external DAC speaker (no AEC on that path). Should be fixed by `robot/patches/huggingface_realtime-mic-echo-gate.patch`; if it still happens, increase `_MIC_MUTE_TAIL_S` in that file (currently 6.0s) and re-apply (`sudo patch ...` or just edit + restart the app).
- **`reachy-s2s` changes** → `export KUBECONFIG=~/claude/nvidia-dgx-orin-kubeconfig.yaml`, edit the `s2s-entrypoint` ConfigMap (`kubectl -n reachy-s2s edit cm s2s-entrypoint`, or push a new `run.sh` via `kubectl create configmap ... --dry-run=client -o yaml | kubectl apply -f -`), bump `INSTALL_MARK` in `run.sh` if you changed the pip install list, then `kubectl -n reachy-s2s rollout restart deployment/reachy-s2s`. Keep `k8s/reachy-s2s-live/` in this repo in sync with what you push — it's the only durable record of the live config. Cold restart takes several minutes (fresh `apt`+`pip` bootstrap every time); watch with `kubectl -n reachy-s2s logs deploy/reachy-s2s -f`.
- **LLM model changed on vLLM** → `kubectl -n reachy-s2s set env deployment/reachy-s2s LLM_MODEL=<new-served-name>` (check `curl http://10.0.0.12:30800/v1/models`), update `k8s/reachy-s2s-live/deployment.yaml` to match.
- Quick health: **`reachy test`** (Mac) exercises motion + audio + happy mode end-to-end. For live conversation, check `kubectl -n reachy-s2s get pods` (should be `1/1 Running`) and tail its logs for a real turn.

## Backups on the robot (rollback safety)
- `~/reachy_talk_data-backup-0.9.0.tgz` — profiles (incl. custom `suse`/`upbeat` + their tools).
- `~/app-custom-backup-0.9.0.tgz` — profiles + startup_settings.
- 0.9.0 app snapshot cached at `~/.cache/huggingface/hub/spaces--pollen-robotics--reachy_mini_conversation_app/snapshots/a52a98aef…`.
- `~/{upbeat,suse}-profile-backup-pre-profilemd-20260828` — pre-`profile.md` sidecar-format originals.
- `config.py.orig-pre-kokoro-voices`, `huggingface_realtime.py.orig-pre-echo-gate` — pristine app files before the two patches in `robot/patches/`.

## Open items
- **Custom tools still inert** — VLM camera, web_search, antennas, mute/unmute need porting to `REACHY_MINI_EXTERNAL_TOOLS_DIRECTORY` Tool classes (see "What changed" above). `camera` needs renaming (e.g. `camera_vlm`) since it collides with a new built-in.
- **Face greeter** — deferred; better as in-app (reuse app frames) or GPU-offloaded recognition.
- **Whistle synth** — WIP prototype (`mac/whistle-synth.py`), "too MIDI", parked for community input.
- **s2s deployment vs repo** — the live deploy (base image + `s2s-entrypoint` ConfigMap + `/pip-site`, now snapshotted in `k8s/reachy-s2s-live/`) still differs from this repo's original `image/` + `k8s/statefulset.yaml` design (baked image, single-node RKE2, StatefulSet); reconcile if you want the repo to be authoritative, or treat `reachy-s2s-live/` as the current source of truth instead.
