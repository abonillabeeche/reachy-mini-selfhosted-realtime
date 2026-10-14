# 11 — Head motion & face recognition (handoff notes)

> Written 2026-09-01 as a session handoff. Covers two coupled features:
> **head motion** (talking sway + face-following) and **face recognition**
> (enroll / identify). They are coupled because *slow, still head motion is
> "picture-friendly"* — the calmer the head, the sharper the frame the
> recogniser gets.
>
> **Read [`09-infrastructure-and-runbook.md`](09-infrastructure-and-runbook.md) first** for endpoints, SSH,
> restart procedure, and the durable-patch pattern. This doc is the layer on top.

---

## 0. TL;DR of the tuned values (IMPORTANT — these are deliberate)

| Setting | Where | Vendor | Tuned | Why |
|---|---|---|---|---|
| Talking sway master | `motion/speech_tapper.py` `SWAY_MASTER` (**both** venvs) + state file | `1.5` | **`0.3`** (default) | Nearly still while talking → picture-friendly, less distracting. |
| Head-tracking easing | `daemon/backend/abstract.py` `self._tracking_alpha` | `0.15` | **`0.06`** | Head *eases* onto a face instead of snapping ("aggressive"). |
| Center filter | `vision/face_tracking.py` `_AdaptiveCenterFilter` | `0.3/0.6/0.02` | **`0.18/0.35/0.03`** | Smooths the detected face *center* (secondary to `_tracking_alpha`). |
| Identify frames | `face_service.py` `IDENTIFY_VOTE_N` | — | `8` (vote) | Multi-frame voting → robust recognition. |

All are captured in `robot/install.sh` step 8 and `robot/patches/`, so a
reinstall keeps them. **Live sway** needs no restart; the tracking/alpha changes
need a daemon restart; tool changes need `restart-current-app` (see §4).

---

## 1. Talking head-sway ("wobble" while speaking)

**What drives it.** `robot.enable_wobbling()` (app `main.py`) turns on the
per-utterance head sway via `motion/head_wobbler.py` → `motion/speech_tapper.py`
(`SwayRollRT`). `SWAY_MASTER` is the master amplitude multiplier.

**The gotcha that cost a session:** wobbling runs in **two** places —

1. an **SDK-side** wobbler that runs **only for the LOCAL backend** (no-op for
   WEBRTC), living in the **app venv** `.../apps_venv/.../reachy_mini/motion/`;
2. a **daemon-side** wobbler (via `SetWobblingCmd`) in the **daemon venv**.

This deployment runs `HF_REALTIME_CONNECTION_MODE=local`, so the **app-venv**
copy is the one actually moving the head. **You must patch `speech_tapper.py` in
BOTH venvs** or the change is a silent no-op. `install.sh` now does both.

**Live-tunable, no restart.** A fresh `SwayRollRT` is created per utterance, and
it re-reads `/opt/reachy-custom/state/sway_master` each time. So:

- `reachy sway 0.3` / `reachy sway off` / `reachy sway status` (writes the file).
- SwiftBar **🧭 Head → Talking sway** presets: Still (0) / Nearly still (0.3) /
  Subtle (0.6) / Lively (1.0) / Vendor (1.5), current value checkmarked.
- Env overrides: `REACHY_SWAY_MASTER` (default), `REACHY_SWAY_MASTER_FILE`.
  Value is clamped 0–3.0.

**The state FILE wins over the default.** If sway seems "stuck" at a value you
didn't pick, `cat /opt/reachy-custom/state/sway_master` — a stale value there
(e.g. `1.5` left by a Vendor-preset click or an old test) overrides the `0.3`
default. Fix with `reachy sway 0.3`.

---

## 2. Face-following (head tracks the nearest face)

**What it is.** Daemon-side *visual* head tracking:
`daemon/backend/abstract.py` `enable_head_tracking` / `step_head_tracking` move
the head server-side toward the detected face. It is **OFF by default and resets
to OFF on every daemon restart**.

**Controls (daemon REST):**
`POST /api/media/tracking/enable` (body `{"weight":1.0}`) / `/disable`;
`GET /api/media/tracking/face`. Fronted by:
- `reachy follow {start|stop|toggle|status}`
- SwiftBar **🧭 Head → Following** toggle.

> **Caveat:** the SwiftBar/CLI follow state is tracked in a **local file**
> (`$TMPDIR/reachy-follow.state`) because there is no read-back endpoint. After a
> daemon restart the daemon is OFF but the toggle may still show ON until you tap
> it. Resync by tapping once, or `printf off > "$TMPDIR/reachy-follow.state"`.

**The aggressiveness knob.** `self._tracking_alpha` in `abstract.py` eases the
head aim toward the target **every control-loop step**
(`linear_pose_interpolation(aim, target, alpha)`). This is the dominant
smoothness control — **lowered 0.15 → 0.06** so following glides instead of
snapping. The `_AdaptiveCenterFilter` alphas in `vision/face_tracking.py` are a
*secondary* smoother on the detected center. Lower `_tracking_alpha` = smoother
but slightly laggier; raise it to chase faster movement.

**Note on identify + following.** `identify_face` no longer depends on following
(see §3). Following is nice for a "she looks at you" feel but is not required for
recognition.

---

## 3. Face recognition (enroll / identify)

**Architecture (no training, no LLM in the match path):**

```
reachy-face-service.service  (localhost:9080, runs face_service.py, daemon venv)
  ├─ /identify  → OpenCV YuNet (detect) + SFace (128-D embed) → cosine match
  └─ /enroll    → guided multi-pose capture → store embeddings
        DB: /home/pollen/reachy-face/known_faces.npz   (authoritative, local)
        + best-effort mirror to Qdrant (demo dashboard; see the plan)
```

- Match threshold: `FACE_MATCH_THRESHOLD` = **0.40** cosine (OpenCV rec. ~0.363).
- `IDENTIFY_MIN_FACE_W` = **110 px**: a detected face narrower than this is
  treated as no-match (rejects tiny background faces). **This matters** — see the
  bug below.
- `IDENTIFY_VOTE_N` = **8**: frames grabbed & voted over per identify.
- Voice tool: `/opt/reachy-custom/tools/identify_face.py` (app venv, httpx only).
- Guided enroll tool: `/opt/reachy-custom/tools/enroll_face.py`.

### 3.1 The "recognises me from SwiftBar but not by voice" bug (FIXED)

`do_identify()` has two paths:

- **With `image_b64`** (old voice tool sent one app JPEG): matched a **single**
  re-encoded, often **downscaled** frame → the face frequently measured
  `< IDENTIFY_MIN_FACE_W` and was rejected, and a single frame can be
  blurred/off-angle. Unreliable.
- **Without an image** (SwiftBar `reachy identify`): the service grabs **8 fresh
  full-res frames from its own camera consumer and votes**. Reliable.

The old voice tool also *assumed follow-tracking kept you centered/sharp* — but
tracking defaults OFF now. **Fix:** `identify_face` now calls `/identify` with
**no image**, so the voice path uses the exact same multi-frame voting as the
proven SwiftBar path (costs ~1–1.5 s; reliability beats the fraction of a
second). The service plays its own shutter cue in that branch.

**Two related knobs seen while debugging:** (1) at conversational distance the
detected face can fall under `IDENTIFY_MIN_FACE_W=110` (a live check measured a
background face at **58 px**) → the service returns `{"name":null,"face_w":58}`.
If a genuinely-enrolled person isn't recognised, first check they're close enough
(lean in), then consider lowering the gate — but it trades off against
false-positives on background faces. (2) The voice tool's
`FACE_IDENTIFY_TIMEOUT_S` was bumped **20 → 30 s**: the service can spend up to
~15 s re-initialising its camera consumer, which surfaced as a `ReadTimeout`
mid-recognition.

### 3.2 Enrollment self-hearing bug (FIXED)

During guided enroll the face service speaks prompts + a "3, 2, 1" countdown out
the AEC-less DAC while the mic is live. Reachy heard her **own** narration, the
STT transcribed it as a user turn, and the vision router fired `camera_vlm` on it
→ she "described the picture she just took." **Fix:** the mic is hardware-gated
OFF via `amixer -c 0 sset Headset,{0,1} nocap` for the whole guided sequence and
restored in a `finally` (same mechanism as `reachy mic off`). Env:
`REACHY_MIC_CARD`, `REACHY_MIC_CONTROLS`, `REACHY_MIC_REOPEN_DELAY_S`.

> **Where the mute lives — the service, not just the tool.** The gate is in
> `face_service.py` `do_enroll()`, so it applies to **every** enroll caller:
> the voice tool, `reachy enroll`, and `reachy enroll-photos` (no-files live
> capture). The voice `enroll_face.py` tool *also* mutes (belt-and-suspenders,
> and it covers its own httpx round-trip) — double-muting is harmless because
> `nocap`/`cap` are idempotent. Earlier the mute was *only* in the voice tool, so
> the CLI paths that POST `/enroll` directly still echoed — that's fixed now.

### 3.3 Voice "enroll me" was silently mis-routing (FIXED) — and it's NOT a built-in framework

Symptom: "I say *enroll me* and she says *next time say Reachy enroll me and I'll
remember your face* — then doesn't find me. Feels like a different built-in
system." It is **our** stack (logs show `_external_tools.enroll_face` /
`identify_face` / `camera_vlm`, and the LLM Qwen paraphrasing the tool's
messages) — there is no hidden Reachy face system.

Root cause (from `journalctl -u reachy-mini-daemon`): on "enroll me, I'm X" the
fast 7B did **not** call `enroll_face`. It *narrated* the capture in text —
"okay, I'm going to take a few pictures, look right at me… 3, 2, 1" — that
narration self-echoed through the mic, and the **vision router matched it**
(`look at me` / `take a picture`) and forced **`camera_vlm`** instead. So the
guided `/enroll` never ran and **nothing was stored** → later `identify_face`
correctly can't find the person.

**Fix: a deterministic ENROLL router**, mirroring the identify router
(`huggingface_realtime.py`, gated by `REACHY_VISION_ROUTER=1`):

- `_ENROLL_INTENT_RE` matches "enroll me", "enroll my face", "remember/learn/
  save my face", "remember me as …". Checked **before** identify and vision
  (most specific wins).
- `_extract_enroll_name` pulls the name from the same utterance ("enroll me, I'm
  Alberto" → `Alberto`), with a stop-word list so "I'm ready" isn't a name.
- If a name is present → force `enroll_face(name=…)` directly (cancels the
  speculative narration, so it can't leak to `camera_vlm`).
- If no name → force `enroll_face` with none (tool returns `need_name`, LLM
  asks) and arm `_enroll_awaiting_name_at`; the next turn's bare name ("Alberto")
  completes it within `REACHY_ENROLL_NAME_FOLLOWUP_S` (20s).

Deployed as the idempotent post-processor `robot/patches/add-enroll-router.py`
(wired into `install.sh` step 7). **Repo-sync debt:** the identify router AND
this enroll router are currently *live edits* on top of the camera-only
`huggingface_realtime-vision-router.patch`. A fresh vendored install applies only
the camera route from the `.patch`; `add-enroll-router.py` then skips gracefully
because its identify anchor is absent. **TODO:** regenerate
`huggingface_realtime-vision-router.patch` from the current deployed file so all
three routes (camera_vlm / identify / enroll) are captured in one diff.

### 3.4 Enroll timing: the tool must outlast the guided capture (FIXED)

The guided capture (intro + 3 poses × spoken prompt + countdown + grab) runs
**~60–65 s** end to end. The `enroll_face` tool timeout was 60 s, so it gave up
~2 s *before* the service finished: the enrollment **saved fine** (the face was
in the DB), but the tool reported `ReadTimeout` → the LLM spoke a "let's try
again" **over the tail of the service's own prompt** (the "two voices at once"),
and the service hit a `BrokenPipeError` writing its 200 back to the gone socket.

Fixes: `enroll_face.py` `FACE_ENROLL_TIMEOUT_S` **60 → 120 s** (must exceed the
capture with margin); the `mac/reachy` guided-enroll `curl --max-time` **90 →
150 s**; `face_service.py` trimmed `FACE_ENROLL_SPEAK_S` 2.5→2.0 and
`FACE_ENROLL_COUNTDOWN_S` 3.0→2.5; and `_send()` now swallows
`BrokenPipeError`/`ConnectionResetError` (logs a warning instead of a traceback)
so an early client hang-up is cosmetic. **Rule of thumb: any enroll client
timeout must be > the service's real capture time, or you get a false failure +
overlapping speech even though the face was saved.**

### 3.5 Adding more pictures (make recognition more robust)

`enroll` **APPENDS** (`np.vstack`) — it never overwrites — and `match()` takes
the **best cosine over all rows** for a name. So more samples = more robust. Two
ways:

1. **Repeat the guided enrollment** (voice "enroll me, I'm <name>", or
   `reachy enroll <name>`, or SwiftBar Enroll). Each run adds 3 poses
   (front/left/right). Do it in different light / angles / distance.
2. **`reachy enroll-photos <name>` with NO files → live guided capture.**
   Stand in front of Reachy and follow her spoken prompts; it appends a few more
   live poses to `<name>` (it just re-runs the guided `/enroll`, which appends).
   This is the "take a few more pictures of me" path — no hunting for files.
3. **`reachy enroll-photos <name> <img ...>` → from photo files.** Uploads the
   images, runs `face_greeter.py enroll` (one embedding per photo with a
   detectable face; also mirrors to Qdrant), then **restarts the face service**
   so its in-memory DB reloads. (The guided/live paths update the running service
   live; the external file path does not, hence the restart.)

Inspect the DB:
```bash
ssh pollen@<robot> "cd reachy-face && /venvs/mini_daemon/bin/python -c \
 \"import numpy as np,collections; d=np.load('known_faces.npz',allow_pickle=True); \
   print(dict(collections.Counter(d['names'])))\""
```

If recognition is still marginal for someone, in order of preference: add more
varied samples (§3.5), make sure the face is close enough (> ~110 px wide), then
only as a last resort lower `FACE_MATCH_THRESHOLD` (risks false positives).

---

## 4. Deploy / restart cheat-sheet

- **Sway amplitude:** `reachy sway <v>` — instant, no restart.
- **Tracking alpha / center filter / speech_tapper code:** daemon restart
  (`sudo systemctl restart reachy-mini-daemon.service`, then
  `POST /api/apps/start-app/reachy_mini_conversation_app`).
- **External tools** (`identify_face.py`, `enroll_face.py`, `camera_vlm.py`):
  redeploy the file, then **`POST /api/apps/restart-current-app`** — reloads the
  app + tool modules WITHOUT a daemon restart. (There is no `stop-app`;
  `restart-current-app` / `stop-current-app` are the real endpoints.)
- **Face service** (`face_service.py`, `face_greeter.py`, or external
  `enroll-photos`): `sudo systemctl restart reachy-face-service.service`.

Everything above is also applied idempotently by `robot/install.sh` on reinstall.
