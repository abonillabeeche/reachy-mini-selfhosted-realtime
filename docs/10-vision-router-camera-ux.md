# 10 — Vision router & camera UX (handoff notes)

> Written 2026-08-30 as a session handoff. Goal: another agent/session can pick
> up the "make Reachy reliably use her camera for appearance/outfit questions,
> with good audio + still-head UX" work without re-deriving anything.
>
> **Read [`09-infrastructure-and-runbook.md`](09-infrastructure-and-runbook.md) first** for endpoints, SSH,
> restart procedure, and the durable-patch pattern. This doc is the vision-specific layer on top.

---

## 1. What the feature is

When the user asks a visual/appearance question ("what am I wearing?", "how many
wristbands do I have?", "what's in front of you?"), we want Reachy to:

1. Actually take a picture and reason about it (not guess from conversation).
2. Give an early cue so the ~10–16s VLM wait isn't dead air.
3. Hold her head still at the moment of capture (no blur).
4. Speak **one** grounded answer in her own voice — not a fabricated guess, not
   the VLM's text read verbatim, no leaked tool names or stage directions.

Two cooperating pieces make this happen:

- **Vision router** (in `huggingface_realtime.py`, gated by `REACHY_VISION_ROUTER=1`):
  intercepts a visual-intent transcript, injects a `camera_vlm` function call,
  tries to cancel the backend's speculative reply, runs the tool, and feeds the
  VLM result back for a grounded spoken reply.
- **`camera_vlm` external tool** (`/opt/reachy-custom/tools/camera_vlm.py`):
  aims the head down, dwells until settled, grabs a frame, fires a shutter
  click, and POSTs the frame to a separate vision model.

---

## 2. Backend quirks you MUST know (these shape every design choice)

The s2s realtime backend is `ws://10.0.0.12:31765/v1/realtime`.

1. **It ignores per-response `instructions` and `conversation:"none"` overrides.**
   So you cannot ask it for a short "filler" response — it will fabricate a full
   answer from session context instead. (This is why the earlier LLM-generated
   filler said things like "you've got a nice shirt and comfy pants" — a guess.)

2. **It fires a speculative response on user-speech-stop.** This often starts
   speaking *before* the router's `response.cancel()` lands. `response.cancel()`
   is **best-effort / racy**, not reliable:
   - When cancel **wins** the race: the speculative is suppressed → but then
     there's ~10–12s of silence until the grounded reply (unless a canned filler
     covers it).
   - When cancel **loses**: the speculative speaks a **fabricated** answer and
     may leak literal `[camera_vlm]` text.

3. Text/conversation LLM is `qwen2.5-7b` @ `http://10.0.0.13:30802/v1` — weak at
   following long negative constraints, so profile rules must be short & blunt.

4. VLM is `qwen2.5-vl-7b` @ `http://10.0.0.10:30801/v1` — **~10 tok/s
   generation.** A rich multi-sentence description IS the ~16s cost; image
   prefill is only ~2s. The user explicitly decided **NOT to shorten** the
   answer ("it's working as designed"). So latency is inherent; cover it with UX,
   don't fight it.

---

## 3. File map (what lives where)

### On the robot (live path)
- `APP=/venvs/apps_venv/lib/python3.12/site-packages/reachy_mini_conversation_app`
- Router: `$APP/huggingface_realtime.py` (patched live)
  - Pristine backup: `$APP/huggingface_realtime.py.pre-vision-router.bak`
- Profile (app ≥1.0 single-file): `.../reachy_talk_data/profiles/upbeat/profile.md`
- External tools dir: `TOOLS=/opt/reachy-custom/tools/` → `camera_vlm.py`
- Sounds: `/opt/reachy-custom/sounds/` → `shutter.wav`, `vision-filler.wav`

### In this repo (source of truth)
- `robot/patches/huggingface_realtime-vision-router.patch` — the router patch,
  applied by `robot/install.sh` via `sudo patch -p0 -N`.
- `robot/external-tools/camera_vlm.py` — deployed to `$TOOLS/camera_vlm.py`.
- `robot/profile-upbeat/profile.md` — mirror of the live profile.
- `robot/sounds/shutter.wav`, `robot/sounds/vision-filler.wav` — deployed sounds.
- `robot/sounds/make_vision_filler.sh` — regen script for the filler clip.
- `robot/install.sh` — orchestrates scp + patch + pyc clear.

---

## 4. What changed THIS session (all still UNCOMMITTED — see §8)

`git status` at handoff:
```
 M docs/08-mac-controls.md
 M docs/09-infrastructure-and-runbook.md
 M k8s/reachy-s2s-live/README.md
 M mac/hammerspoon-push-to-talk.lua
 M mac/reachy
 M robot/external-tools/camera_vlm.py
 M robot/install.sh
 M robot/patches/huggingface_realtime-vision-router.patch
 M robot/profile-upbeat/profile.md
?? robot/sounds/make_vision_filler.sh
?? robot/sounds/vision-filler.wav
```
(Plus this new file, `docs/10-vision-router-camera-ux.md`.)

### 4a. `huggingface_realtime.py` (patch regenerated + deployed live)
- **Canned-WAV filler** replaced the old LLM-generated filler. Constants:
  ```python
  _VISION_FILLER_ENABLED = os.environ.get("REACHY_VISION_FILLER", "0") == "1"  # DEFAULT OFF
  _VISION_FILLER_WAV     = os.environ.get("REACHY_VISION_FILLER_WAV", "/opt/reachy-custom/sounds/vision-filler.wav")
  _VISION_FILLER_CLIP_S  = float(os.environ.get("REACHY_VISION_FILLER_CLIP_S", "1.3"))
  _VISION_FILLER_DELAY_S = float(os.environ.get("REACHY_VISION_FILLER_DELAY_S", "1.5"))
  _VISION_FORCE_DEBOUNCE_S = float(os.environ.get("REACHY_VISION_FORCE_DEBOUNCE_S", "10.0"))
  ```
  `_speak_vision_filler_after` → renamed `_play_vision_filler_after`: plays the
  canned WAV via `deps.reachy_mini.media.play_sound(...)` in an executor and
  extends `_assistant_audio_mute_until`; **returns early if not
  `_VISION_FILLER_ENABLED`**. Call site: `asyncio.ensure_future(self._play_vision_filler_after(_VISION_FILLER_DELAY_S))`.
  - **Filler is DISABLED by default** — the user chose "shutter + her own voice"
    over the mismatched Samantha voice (see §6). So the WAV ships but doesn't play.
- **Echo-gate hardware latency** `_MIC_MUTE_HW_LATENCY_S` bumped `2.0 → 2.75`
  (`REACHY_MIC_MUTE_HW_LATENCY_S`) to stop assistant audio bleeding into the mic.
- **Double-fire dedupe** in the receive loop: STT was emitting the *same* final
  transcript twice → two forced `camera_vlm` calls → two captures + "Cannot
  generate a response while function call outputs are pending". Guards added:
  `self._last_vision_forced_transcript`, `self._last_vision_forced_at`, plus the
  existing `_vision_routed_item_ids` / `_vision_route_awaiting_tool`. A
  normalized-transcript match within `_VISION_FORCE_DEBOUNCE_S` (10s) is dropped.
  **Confirmed holding** — 1 call/turn in the last two log captures.

### 4b. `camera_vlm.py`
- Added env knobs `REACHY_VLM_MAX_TOKENS` (default 220) and
  `REACHY_VLM_BREVITY_DIRECTIVE` (default ""). Net behavior unchanged — a brevity
  experiment was **reverted** per the user (keep the detailed answer).
- Capture choreography unchanged: stop tracking → aim 10° down
  (`AIM_SETTLE_S=0.85`) → dwell `AIM_CAPTURE_EXTRA_S=0.5` → grab frame → shutter
  (threaded) → kick off VLM request → ease back (overlaps VLM) → resume tracking.

### 4c. `profile.md` (live + repo mirror)
Two rules added (kept short because the 7B ignores long constraints):
- In **USING TOOL RESULTS**: never read the camera_vlm description verbatim;
  NEVER say "in the image/picture/photo"; rephrase as her own observation; don't
  over-specify details the description didn't give.
- In **NEVER LEAK INTERNAL STATE**: never speak stage directions / action
  narration ("confirms with a nod", "*smiles*", "calls camera_vlm"); say ONLY
  the words spoken aloud.

### 4d. sounds + install.sh
- `robot/sounds/vision-filler.wav` (48kHz mono Int16, ~1.14s, macOS
  `say -v Samantha "Let me take a look!"`) + `make_vision_filler.sh` to regen.
- `install.sh` gained a block to scp+install `vision-filler.wav` alongside
  `shutter.wav`.

---

## 5. OPEN ISSUES (start here next session)

### 5a. Racy speculative reply — the biggest UX problem
The backend's speculative response is a coin flip (see §2.2):
- cancel wins → **~10–12s of silence** after the shutter, then the grounded
  reply. (This is what the user got on the last test: shutter, silence, answer.)
- cancel loses → speculative **fabricates** + may leak `[camera_vlm]`.

Neither is acceptable long-term. **Decision needed** (was going to ask, user
went to bed): pick ONE reliable early cue. Options:
  1. Re-enable the canned filler (`REACHY_VISION_FILLER=1`) but **regenerate it
     in Reachy's own voice** (Kokoro `af_heart`, not macOS Samantha) so it isn't
     a jarring third voice. This is probably the intended endpoint — the user
     picked "shutter + her own voice", which only works if the cue is *her* voice.
  2. Find a **deterministic** way to suppress the speculative (server-side, or a
     guaranteed-early cancel) so silence is the only outcome, then rely on the
     canned filler for the cue.
The shutter click already fires reliably at capture — that part is good.

### 5b. Head still moving during capture
Tracking IS disabled before the grab (`Head tracking disabled` is logged at
capture time), so the visible motion is the **aim-down + ease-back
choreography** plus tracking re-acquiring — not a broken still-frame guarantee.
Frames have come back clean in warm/settled sessions, but blur shows up when the
turn starts from **sleep or a fresh restart** (head still waking/acquiring, aim
starts from an unsettled pose, 1.35s dwell isn't enough to damp).

Robust fixes to try (in `camera_vlm.py`):
  - Gate capture on the **movement queue being idle** rather than a fixed
    `sleep(AIM_SETTLE_S + AIM_CAPTURE_EXTRA_S)`.
  - Increase `AIM_CAPTURE_EXTRA_S` / `AIM_SETTLE_S` for margin.
  - Grab 2–3 frames and keep the sharpest (variance-of-Laplacian).
Workaround for testing: always `reachy wake` and let her settle before testing;
don't test straight out of sleep.

### 5c. Filler currently OFF → no early cue
Consequence of 5a option not yet chosen. Right now: shutter, then (usually)
silence until the grounded reply. Ties directly to 5a.

### 5d. Name "Richie" bug — DEPRIORITIZED by the user ("not worth going after").
Profile already has a hard name/pronunciation rule. Leave it unless asked.

### 5e. FIXED 2026-08-31 — router regex missed "show(ing)" and bare "camera" mentions
Reported symptom: user asked "what did you think about my glasses" (worked,
grounded reply). Minutes later "what am I showing you" got a **stale repeat**
of the glasses answer (no new capture), and even the explicit "use the camera
to see what I'm showing you" still didn't take a picture.

Root cause: `_VISION_INTENT_RE` had no alternative matching "show"/"showing"
or a bare "camera" mention, so neither transcript tripped the deterministic
router. Both fell through to the LLM's own tool-calling judgment, which
(per [[reachy-vision-tool-calling]]) only calls `camera_vlm` ~33% of the time
and otherwise answers from stale conversation history — hence the repeated
glasses description even after an explicit "use the camera" instruction.

Fix: added `showing`, `camera`, and (per user request, for phrasings like
"look at me and tell me what is this") a bare `look` to the keyword-bucket
alternative in `_VISION_INTENT_RE`
(`robot/patches/huggingface_realtime-vision-router.patch`, also hand-patched
live and verified the live file re-diffs byte-identical to the repo patch).
Verified offline that all four transcripts (glasses, "what am I showing you",
"use the camera...", "look at me...") now match. Deployed via
`restart-current-app` (app was running, not asleep), confirmed clean restart
+ `camera_vlm` still registered in both journal captures.

Tradeoff to know about: bare `look` is a common word ("you look nice", "let's
look for X") and will now force a camera capture (shutter click + ~10-16s
VLM round trip) on any mention, which could feel intrusive if it false-fires
mid-conversation. Watch for this in the next live test; if it's too eager,
narrow it back to phrase-level alternatives (`look at`, `take a look`, etc.)
instead of the bare word.

**Not yet confirmed by a live user test** — still uncommitted per §8.

### 5f. FIXED (pending live confirmation) 2026-08-31 — VLM answers vague on held objects
Reported symptom: asked "what am I showing you" while holding a tape measure;
the grounded reply described a generic scene and confirmed something was
being shown/held, but never named the object.

Root cause is on the **VLM side, not the 7B**: `camera_vlm.py` sent the VLM
nothing but the raw user transcript as the text prompt
(`_ask_vlm`, `f"{VLM_BREVITY_DIRECTIVE}{question}"`) — no instruction to
commit to naming what it sees. The 7B never sees the image at all; it only
paraphrases the VLM's returned `description`, and `profile.md` explicitly
tells it not to add specificity beyond what that description gives (correct
behavior — it can't invent the object name the VLM didn't provide). So a
vague VLM description is unfixable from the 7B/profile side; it has to be
fixed at the VLM prompt.

Fix: added `VLM_SYSTEM_DIRECTIVE` (env `REACHY_VLM_SYSTEM_DIRECTIVE`) to
`camera_vlm.py`, sent as a separate `system` message alongside the user's
question, instructing the VLM to name concrete objects (not "something"/"an
object") and to name a held/shown item first before answering. Verified
against the live VLM endpoint (`10.0.0.10:30801`) with a synthetic test image
that the payload shape works and the model does commit to a concrete name
when confident. **Could not reproduce the original vague-tape-measure case
synthetically** (no real photo, per the no-screen/audio-capture constraint) —
needs a live test next time the user shows her a real object.

---

## 6. Design decisions the user made (don't re-litigate)

- **Keep the detailed VLM answer** — latency is by design; don't shorten.
- **"Shutter + her own voice"** for the early cue (NOT a different TTS voice).
  The Samantha canned filler was disabled because it was a jarring third voice
  layered on shutter + speculative.
- The head-aim angle is 10° (was 20→16→10, repeatedly "moving too much").

---

## 7. Deploy / verify / restart

```bash
source ~/.config/reachy/env      # ROBOT_IP, SSH creds — NEVER hardcode the password
# From repo root, deploy everything (patch + tools + sounds):
bash robot/install.sh            # applies patch -p0 -N, scp tools/sounds, clears pyc

# Restart the app (see 09-...runbook for the 400-if-stopped gotcha):
curl -X POST http://$ROBOT_IP:8000/api/apps/restart-current-app        # if running
curl -X POST http://$ROBOT_IP:8000/api/apps/start-app/reachy_mini_conversation_app  # if stopped
```
**`start-app` wakes the robot from sleep — ASK the user before doing it.** (I
once woke her out of a deliberate sleep with `start-app`; don't repeat that.)

### Regenerate the router patch after editing the live file
```bash
cd $APP
diff -u --label huggingface_realtime.py.orig --label huggingface_realtime.py \
  huggingface_realtime.py.pre-vision-router.bak huggingface_realtime.py || true
# (diff exits 1 when files differ — the `|| true` keeps the pipeline happy)
```
Copy that into `robot/patches/huggingface_realtime-vision-router.patch`.

### Capture a live log for a test turn
```bash
ssh $ROBOT 'sudo bash -c "setsid journalctl -u reachy-mini-daemon.service -f -o short-iso --since now >/tmp/vlmcapN.log 2>&1 &"'
```
Grep for: `forcing camera_vlm`, `Head tracking disabled`, `cancelling
speculative`, `role=assistant content=`, `response.created`, first audio delta.

### Env knobs summary
| var | default | effect |
|---|---|---|
| `REACHY_VISION_ROUTER` | 1 | enable the router |
| `REACHY_VISION_FILLER` | 0 | canned filler OFF |
| `REACHY_VISION_FILLER_WAV` | .../vision-filler.wav | filler clip |
| `REACHY_VISION_FORCE_DEBOUNCE_S` | 10 | dup-transcript window |
| `REACHY_MIC_MUTE_HW_LATENCY_S` | 2.75 | echo-gate tail |
| `REACHY_VLM_MAX_TOKENS` | 220 | VLM answer length |
| `REACHY_VLM_BREVITY_DIRECTIVE` | "" | prepend to VLM prompt |
| `REACHY_CAMERA_AIM_SETTLE_S` | 0.85 | aim move duration |
| `REACHY_CAMERA_CAPTURE_EXTRA_S` | 0.5 | dwell before grab |
| `REACHY_CAMERA_SHUTTER` | 1 | shutter click on/off |

---

## 8. Status / standing constraints

- **Nothing is committed.** All of §4 is deployed to the robot but HELD out of
  git pending the user's confirmation of a clean live test.
- **NEVER hardcode the robot password** — always `source ~/.config/reachy/env`.
- **"Check it, don't just reboot."** Diagnose from logs first.
- **Don't wake the robot from sleep without asking** (`start-app` wakes her).
- **Do not use screen or audio capture on the Mac.** If a test image is ever
  needed, use a synthetic/stock image sent only to the LAN VLM.
- **Hold commits** until the user confirms the live test.
