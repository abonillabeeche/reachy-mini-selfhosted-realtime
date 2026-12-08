#!/usr/bin/env python3
"""Local face service for Reachy Mini — runs in the daemon venv (has cv2 +
reachy_mini + MediaManager). Exposes a tiny stdlib HTTP API on localhost so the
conversation-app tools (identify_face / enroll_face, which live in the app venv
and only have httpx) can trigger recognition/enrollment without needing cv2.

Why a service (not in the tools): cv2/onnxruntime + the SFace models live in the
daemon venv; the app venv doesn't have them. This service holds one FaceGreeter
+ one MediaManager(LOCAL) (a second camera consumer, same as livecam.py) and
does capture + embed + match + guided enrollment. Pattern mirrors the repo's
other stdlib http.server exporters (tegra-exporter, power-scraper) — no FastAPI.

Endpoints (all localhost:9080):
  GET  /healthz            -> {"ok", "enrolled", "qdrant"}
  POST /identify           -> {"name": <str|null>, "score": <float>}
  POST /enroll  {"name"}   -> {"enrolled", "accepted", "poses"} | {"error"}

Guided enrollment speaks canned WAV prompts through the daemon (play_sound), and
ALWAYS waits a settle window after each spoken prompt before the shutter — the
robot nudges its head while audio plays, so we let it stop first (this is the
"...I'll take a picture in 3 seconds" countdown the operator asked for).

Config (env):
  FACE_SERVICE_PORT       default 9080
  DAEMON_BASE             default http://localhost:8000
  FACE_ENROLL_POSES       default "front,left,right" (comma-sep prompt keys)
  FACE_ENROLL_SPEAK_S     default 2.5  (speak + head-settle after a prompt)
  FACE_ENROLL_COUNTDOWN_S default 3.0  (the "3..2..1" window; frame grabbed after)
  FACE_ENROLL_GRAB_N      default 6    (frames sampled per pose)
  IDENTIFY_VOTE_N         default 8    (frames voted over per identify)
  plus qdrant_mirror.* (FACE_QDRANT_ENABLED / QDRANT_URL / ...)
"""
from __future__ import annotations
import json
import logging
import os
import subprocess
import sys
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.error
import urllib.request

import base64

import cv2
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from reachy_mini.media.media_manager import MediaManager, MediaBackend  # noqa: E402
from face_greeter import FaceGreeter  # noqa: E402
import qdrant_mirror  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
log = logging.getLogger("face.service")

PORT = int(os.environ.get("FACE_SERVICE_PORT", "9080"))
DAEMON_BASE = os.environ.get("DAEMON_BASE", "http://localhost:8000").rstrip("/")
POSES = [p.strip() for p in os.environ.get("FACE_ENROLL_POSES", "front,left,right").split(",") if p.strip()]
SPEAK_S = float(os.environ.get("FACE_ENROLL_SPEAK_S", "2.0"))
COUNTDOWN_S = float(os.environ.get("FACE_ENROLL_COUNTDOWN_S", "2.5"))
# Extra gap after a prompt finishes (head-settle / breathing room). The
# countdown uses a tiny pad so the shot lands right on "one".
PROMPT_PAD_S = float(os.environ.get("FACE_ENROLL_PROMPT_PAD_S", "0.6"))
COUNTDOWN_PAD_S = float(os.environ.get("FACE_ENROLL_COUNTDOWN_PAD_S", "0.15"))
GRAB_N = int(os.environ.get("FACE_ENROLL_GRAB_N", "6"))
VOTE_N = int(os.environ.get("IDENTIFY_VOTE_N", "8"))
# Reject faces smaller than this (px wide, full-res frame) on identify — a small
# face is almost always a bystander/photo/screen in the background, not the
# person being addressed. The user being recognized is close + centered.
IDENTIFY_MIN_FACE_W = int(os.environ.get("IDENTIFY_MIN_FACE_W", "110"))

# Mic gate for enrollment. Guided enroll speaks prompts + a 3-2-1 countdown out
# the AEC-less DAC while the mic is live; without this the robot hears its OWN
# narration, the STT transcribes it, and the vision router fires camera_vlm
# ("describes the picture it just took"). We hardware-gate the XMOS mic OFF for
# the whole guided sequence and restore it in a finally — same amixer mechanism
# as `reachy mic off`. Doing it HERE (not just in the enroll_face voice tool)
# means every caller is covered: voice, `reachy enroll`, `reachy enroll-photos`.
MIC_CARD = os.environ.get("REACHY_MIC_CARD", "0")
MIC_CONTROLS = tuple(c.strip() for c in os.environ.get(
    "REACHY_MIC_CONTROLS", "Headset,0;Headset,1").split(";") if c.strip())
MIC_REOPEN_DELAY_S = float(os.environ.get("REACHY_MIC_REOPEN_DELAY_S", "0.6"))

# Prompt WAVs (uploaded to the daemon at startup from ./greetings). Played by
# filename via /api/media/play_sound {"file": ...}.
PROMPT_WAVS = {
    "intro": "face_enroll_intro.wav",
    "front": "face_enroll_front.wav",
    "left": "face_enroll_left.wav",
    "right": "face_enroll_right.wav",
    "countdown": "face_enroll_countdown.wav",
    "done": "face_enroll_done.wav",
    "noface": "face_enroll_noface.wav",
    "shutter": "shutter.wav",
}

_lock = threading.Lock()  # serialize camera ops (one camera, one enroll at a time)
_greeter: FaceGreeter | None = None
_cam: MediaManager | None = None


# ------------------------------- daemon helpers -------------------------------
def _daemon_play(key: str) -> None:
    """Play a canned prompt WAV through the daemon speaker (best-effort)."""
    fname = PROMPT_WAVS.get(key)
    if not fname:
        return
    body = json.dumps({"file": fname}).encode()
    for attempt in (1, 2):
        try:
            req = urllib.request.Request(f"{DAEMON_BASE}/api/media/play_sound",
                                         data=body, headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=5).read()
            return
        except urllib.error.HTTPError as e:
            # SDK >=1.14 answers 404 for a missing sound (it used to be a silent
            # "ok"). Uploads live in the daemon's /tmp/reachy_mini_sounds, which
            # a daemon update/restart can wipe while this service keeps running,
            # so re-upload the prompts once and retry.
            if e.code == 404 and attempt == 1:
                log.info("prompt %s missing on daemon; re-uploading prompts", fname)
                _upload_prompts()
                continue
            log.warning("play_sound(%s) failed: HTTP %s", fname, e.code)
            return
        except Exception as e:
            log.debug("play_sound(%s) failed: %s", fname, e)
            return


_dur_cache: dict[str, float] = {}


def _clip_seconds(key: str) -> float:
    """Length of a prompt WAV in seconds (0.0 if unknown). Cached."""
    fname = PROMPT_WAVS.get(key)
    if not fname:
        return 0.0
    if fname not in _dur_cache:
        try:
            with wave.open(os.path.join(HERE, "greetings", fname), "rb") as w:
                _dur_cache[fname] = w.getnframes() / float(w.getframerate())
        except Exception:
            _dur_cache[fname] = 0.0
    return _dur_cache[fname]


def _say(key: str, min_wait: float, pad: float = PROMPT_PAD_S) -> None:
    """Play a prompt and block until it has finished (clip length + pad), never
    less than min_wait. play_sound returns immediately, so fixed sleeps shorter
    than the clip let the NEXT prompt cut this one off mid-sentence."""
    _daemon_play(key)
    time.sleep(max(min_wait, _clip_seconds(key) + pad))


def _upload_prompts() -> None:
    """(Re)upload prompt WAVs to the daemon's ephemeral sound dir at startup."""
    gdir = os.path.join(HERE, "greetings")
    for fname in set(PROMPT_WAVS.values()):
        path = os.path.join(gdir, fname)
        if not os.path.exists(path):
            continue
        try:
            with open(path, "rb") as f:
                data = f.read()
            boundary = "----facesvc"
            body = (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="file"; filename="{fname}"\r\n'
                f"Content-Type: audio/wav\r\n\r\n"
            ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
            req = urllib.request.Request(
                f"{DAEMON_BASE}/api/media/sounds/upload", data=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
            urllib.request.urlopen(req, timeout=15).read()
            log.info("uploaded prompt %s", fname)
        except Exception as e:
            log.debug("upload %s failed: %s", fname, e)


# ------------------------------- camera helpers -------------------------------
def _ensure_cam() -> MediaManager | None:
    global _cam
    if _cam is not None and _cam.get_frame() is not None:
        return _cam
    _cam = MediaManager(backend=MediaBackend.LOCAL)
    t0 = time.time()
    while time.time() - t0 < 15.0:
        if _cam.get_frame() is not None:
            return _cam
        time.sleep(0.2)
    return _cam


def _grab(n: int, gap: float = 0.15):
    cam = _ensure_cam()
    frames = []
    if cam is None:
        return frames
    for _ in range(n):
        f = cam.get_frame()
        if f is not None:
            frames.append(f)
        time.sleep(gap)
    return frames


def _best_embedding_from(frames) -> np.ndarray | None:
    """Return the embedding of the single biggest face across `frames`.

    Rejects a pose where NO frame has exactly one usable face-ish detection is
    handled by the caller; here we just take the largest face seen.
    """
    best = None  # (area, embedding)
    for fr in frames:
        faces = _greeter.detect(fr)
        if len(faces) == 0:
            continue
        areas = faces[:, 2] * faces[:, 3]
        i = int(np.argmax(areas))
        emb = _greeter.embedding(fr, faces[i])
        if best is None or areas[i] > best[0]:
            best = (float(areas[i]), emb)
    return None if best is None else best[1]


# --------------------------------- mic gate ----------------------------------
def _set_mic_capture(enabled: bool) -> bool:
    """Hardware-gate the XMOS mic on/off via amixer (best-effort). Returns True
    if every control switched. `nocap` mutes capture; `cap` re-enables it."""
    verb = "cap" if enabled else "nocap"
    ok = True
    for ctrl in MIC_CONTROLS:
        try:
            rc = subprocess.run(
                ["amixer", "-c", MIC_CARD, "sset", ctrl, verb],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            ).returncode
            ok = ok and rc == 0
        except Exception:
            log.exception("amixer %s %s failed", ctrl, verb)
            ok = False
    return ok


# ------------------------------- operations ----------------------------------
def _match_biggest(fr) -> tuple[str | None, float, int, np.ndarray | None]:
    """Match the biggest face in one frame, rejecting too-small (background) faces.

    Returns (name, score, face_width_px, embedding). name is None if below the
    match threshold OR the face is smaller than IDENTIFY_MIN_FACE_W.
    """
    faces = _greeter.detect(fr)
    if len(faces) == 0:
        return None, 0.0, 0, None
    areas = faces[:, 2] * faces[:, 3]
    i = int(np.argmax(areas))
    w = int(faces[i, 2])
    emb = _greeter.embedding(fr, faces[i])
    if w < IDENTIFY_MIN_FACE_W:
        return None, 0.0, w, emb   # too small -> treat as no match (likely background)
    name, score = _greeter.match(emb)
    return name, score, w, emb


def do_identify(image_b64: str | None = None) -> dict:
    """Recognize the biggest (close/centered) face.

    If image_b64 is given (the voice tool aims the head + grabs a sharp frame,
    then sends it here), match that single frame. Otherwise grab live frames
    from our own camera consumer and vote (the SwiftBar/CLI path); that path
    also plays the shutter cue since nothing else did.
    """
    with _lock:
        if image_b64:
            arr = np.frombuffer(base64.b64decode(image_b64), dtype=np.uint8)
            fr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            frames = [fr] if fr is not None else []
        else:
            _daemon_play("shutter")   # "picture taken" cue (CLI/SwiftBar path)
            frames = _grab(VOTE_N)
        if not frames:
            return {"name": None, "score": 0.0, "error": "no frame"}

        votes: dict[str, list[float]] = {}
        best_raw = 0.0
        best_w = 0
        last_emb = None
        for fr in frames:
            if fr is None:
                continue
            name, score, w, emb = _match_biggest(fr)
            best_raw = max(best_raw, score)
            best_w = max(best_w, w)
            if emb is not None:
                last_emb = emb
            if name:
                votes.setdefault(name, []).append(score)

        # Fire-and-forget shadow query so the vector DB shows real query traffic.
        try:
            if last_emb is not None:
                qdrant_mirror.search(last_emb)
        except Exception:
            pass

        if not votes:
            return {"name": None, "score": round(best_raw, 3), "face_w": best_w}
        who = max(votes, key=lambda k: len(votes[k]))
        return {"name": who, "score": round(max(votes[who]), 3),
                "frames": len(frames), "face_w": best_w}


def do_enroll(name: str) -> dict:
    name = (name or "").strip()
    if not name:
        return {"error": "name required"}
    with _lock:
        # Gate the mic OFF for the WHOLE guided sequence so the robot never hears
        # its own spoken prompts/countdown (self-echo → camera_vlm). Restored in
        # the finally even on error/exception.
        mic_muted = _set_mic_capture(False)
        if mic_muted:
            log.info("do_enroll: muted mic for guided capture")
        else:
            log.warning("do_enroll: could not mute mic; proceeding anyway")
        try:
            _say("intro", SPEAK_S)
            collected: list[np.ndarray] = []
            pose_results = {}
            for pose in POSES:
                _say(pose, SPEAK_S)         # "look at me" / "turn to your left" / ... (waits for clip end + settle)
                _say("countdown", COUNTDOWN_S, COUNTDOWN_PAD_S)  # "ready? three... two... one"
                _daemon_play("shutter")     # click at the capture instant (like camera_vlm)
                frames = _grab(GRAB_N)
                emb = _best_embedding_from(frames)
                if emb is None:
                    pose_results[pose] = "no_face"
                    _say("noface", SPEAK_S)
                    continue
                collected.append(emb)
                pose_results[pose] = "ok"
            if not collected:
                return {"error": "no usable faces captured", "poses": pose_results}
            _greeter.enroll(name, collected)   # saves npz + best-effort Qdrant mirror
            _say("done", 0.0, 0.0)          # finish "got it!" before the mic reopens
            return {
                "enrolled": name,
                "accepted": len(collected),
                "poses": pose_results,
                "total_db": len(_greeter.names),
                "qdrant": qdrant_mirror.enabled(),
            }
        finally:
            if mic_muted:
                time.sleep(MIC_REOPEN_DELAY_S)   # let the "done" cue finish first
                _set_mic_capture(True)
                log.info("do_enroll: mic unmuted")


# ------------------------------- HTTP layer ----------------------------------
class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, obj: dict) -> None:
        payload = json.dumps(obj).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            # The client (usually the app tool) gave up / timed out before we
            # finished the guided capture. The work still completed (e.g. the
            # enrollment saved); just don't spam a traceback writing to a dead
            # socket. Raising timeouts on the caller side is the real fix.
            log.warning("client disconnected before response (code=%s) — ignoring", code)

    def _read_json(self) -> dict:
        n = int(self.headers.get("Content-Length", 0) or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def do_GET(self):  # noqa: N802
        if self.path.rstrip("/") == "/healthz":
            self._send(200, {"ok": True, "enrolled": len(_greeter.names),
                             "qdrant": qdrant_mirror.enabled()})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        path = self.path.rstrip("/")
        try:
            if path == "/identify":
                self._send(200, do_identify(self._read_json().get("image_b64")))
            elif path == "/enroll":
                self._send(200, do_enroll(self._read_json().get("name", "")))
            else:
                self._send(404, {"error": "not found"})
        except Exception as e:
            log.exception("request failed")
            self._send(500, {"error": f"{type(e).__name__}: {e}"})

    def log_message(self, fmt, *args):  # quieter default logging
        log.info("%s - %s", self.address_string(), fmt % args)


def main():
    global _greeter
    _greeter = FaceGreeter()
    log.info("FaceGreeter loaded: %d embeddings, qdrant=%s (%s)",
             len(_greeter.names), qdrant_mirror.enabled(),
             qdrant_mirror.QDRANT_URL if qdrant_mirror.enabled() else "off")
    _upload_prompts()
    if qdrant_mirror.enabled():
        qdrant_mirror.ensure_collection()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    log.info("face service listening on 127.0.0.1:%d", PORT)
    srv.serve_forever()


if __name__ == "__main__":
    main()
