#!/usr/bin/env python3
"""Reachy Mini announcer: turns webhook events into speech on the robot.

POST /webhook   a Garage Heimdall event (JSON); spoken if the kind is enabled
POST /say       {"text": "..."} speak arbitrary text (testing)
POST /mute      {"minutes": 60} (0 unmutes)
GET  /          status + the last announcements

Speech is rendered with Kokoro (CPU) in the same voice the conversation app
uses, uploaded once to the robot daemon (/api/media/sounds/upload, the file
name is a hash of the text) and played with /api/media/play_sound. Playback
waits while the robot is running a move. Right before playing, the
conversation app's mic echo gate is extended for the clip length + a tail
(POST :7860/api/echo_mute) so the robot doesn't transcribe its own announcement.

Config: JSON file at $ANNOUNCER_CONFIG (see config.example.json).
"""
import hashlib
import io
import json
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CFG_PATH = os.environ.get("ANNOUNCER_CONFIG", "/config/announcer.json")
DEFAULTS = {
    "robot_url": "http://reachy-mini.local:8000",
    "voice": "af_heart",
    "speed": 1.0,
    "volume_gain": 1.0,
    "events": ["door", "arrival", "departure", "person", "pet", "face"],
    "quiet_hours": "",            # "22:30-07:00", local time (TZ env)
    "cooldown_seconds": {"door": 0, "arrival": 30, "departure": 30, "person": 180, "pet": 300, "face": 300, "vehicle": 60},
    "person_wait_for_face": 6,    # hold "someone is in the garage" this long in case a face match follows
    "max_event_age": 90,          # drop events older than this (retries, backlog)
    "move_wait_max": 10,
    # The robot hears its own announcement (daemon playback bypasses the
    # conversation app's echo gate). Before playing, ask the conversation app
    # (POST <conversation_url>/api/echo_mute?seconds=N) to gate the mic for the
    # clip length + echo_mute_tail. "" = robot_url host, port 7860.
    "conversation_url": "",
    "echo_mute_tail": 3.0,
    "pronounce": {},              # {"Mach-E": "Mack E"}: spoken spelling of names
    "phrases": {
        "door_open": "The garage door is opening.",
        "door_closed": "The garage door is closing.",
        "arrival": "The {vehicle} just arrived.",
        "departure": "The {vehicle} just left.",
        "person": "Someone is in the garage.",
        "people": "There are {n} people in the garage.",
        "face": "{name} is in the garage.",
        "face_driveway": "{name} is in the driveway.",
        "person_driveway": "Someone is in the driveway.",
        "people_driveway": "There are {n} people in the driveway.",
        "pet": "There is a {species} in the garage.",
        "pets": "There are {n} {species}s in the garage.",
        "pet_named": "Looks like {name} is in the garage.",
        "test": "This is a test announcement from Garage Heimdall.",
    },
}


def load_cfg():
    c = json.loads(json.dumps(DEFAULTS))
    try:
        with open(CFG_PATH) as f:
            user = json.load(f)
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(c.get(k), dict):
                c[k].update(v)
            else:
                c[k] = v
    except FileNotFoundError:
        pass
    return c


CFG = load_cfg()
log_lock = threading.Lock()
history = []          # newest first
last_said = {}        # cooldown key -> time
muted_until = 0.0
pending_person = {}   # token -> time; cancelled by a face event
jobs = queue.Queue()


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def remember(kind, text, status):
    with log_lock:
        history.insert(0, {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "kind": kind, "text": text, "status": status})
        del history[50:]


# ------------------------------------------------------------------ phrasing
NUM = {2: "two", 3: "three", 4: "four", 5: "five"}


def first_int(text):
    m = re.match(r"\s*(\d+)\s", text or "")
    return int(m.group(1)) if m else 1


def subject(text, verb_re):
    """'Mach-E arrived (plate …)' -> 'Mach-E'"""
    m = re.match(rf"\s*(.+?)\s+(?:{verb_re})\b", text or "")
    return m.group(1).strip() if m else None


def phrase_for(ev):
    """(cooldown key, sentence) or None if this event shouldn't be spoken."""
    P, kind, text = CFG["phrases"], ev.get("kind"), ev.get("text", "")
    if text.startswith("Test notification"):    # Heimdall Settings -> Notifications -> Send test
        return "test", P["test"]
    if kind == "door":
        if "learned" in text.lower():
            return None
        opened = "opened" in text.lower()
        return f"door:{opened}", P["door_open" if opened else "door_closed"]
    if kind == "arrival":
        if "arrived" not in text:     # "… is home" = first seen at startup, not news
            return None
        v = subject(text, "arrived") or "car"
        return f"arrival:{v}", P["arrival"].format(vehicle=v)
    if kind == "departure":
        v = subject(text, "left") or "car"
        return f"departure:{v}", P["departure"].format(vehicle=v)
    out = ev.get("camera") == "driveway"   # Heimdall's second, outdoor camera
    if kind == "face":
        name = ev.get("person") or subject(text, "recognized|is in")
        return (f"face:{name}", P["face_driveway" if out else "face"].format(name=name)) if name else None
    if kind == "person":
        n = first_int(text)
        sfx = "_driveway" if out else ""
        return "person", P["people" + sfx].format(n=NUM.get(n, n)) if n > 1 else P["person" + sfx]
    if kind == "vehicle":   # driveway vehicles: "Pickup (ABC 123) approaching the driveway" -> "Pickup approaching the driveway."
        if ev.get("action") in ("identified", "is_parked"):
            return None
        return f"vehicle:{ev.get('action')}:{ev.get('vehicle') or ev.get('plate') or ''}", re.sub(r"\s*\([^)]*\)", "", text) + "."
    if kind == "pet":
        if ev.get("pet"):
            return f"pet:{ev['pet']}", P["pet_named"].format(name=ev["pet"])
        species = "dog" if re.search(r"\bdogs?\b", text, re.I) else "cat"
        n = first_int(text)
        s = P["pets"].format(n=NUM.get(n, n), species=species) if n > 1 else P["pet"].format(species=species)
        return f"pet:{species}", s
    return None


def spoken(text):
    for word, say in CFG["pronounce"].items():
        text = re.sub(rf"(?<!\w){re.escape(word)}(?!\w)", say, text)
    return text


def in_quiet_hours():
    q = CFG.get("quiet_hours") or ""
    m = re.match(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})$", q)
    if not m:
        return False
    a, b = int(m[1]) * 60 + int(m[2]), int(m[3]) * 60 + int(m[4])
    now = datetime.now().hour * 60 + datetime.now().minute
    return a <= now < b if a < b else (now >= a or now < b)


# ------------------------------------------------------------------ speech
_pipe = None
_pipe_lock = threading.Lock()


def render(text):
    """Kokoro -> 16-bit mono WAV bytes."""
    global _pipe
    import numpy as np
    import soundfile as sf
    with _pipe_lock:
        if _pipe is None:
            from kokoro import KPipeline
            _pipe = KPipeline(lang_code="a", repo_id="hexgrad/Kokoro-82M")
        chunks = [a.numpy() if hasattr(a, "numpy") else a
                  for _, _, a in _pipe(text, voice=CFG["voice"], speed=float(CFG["speed"]))]
    audio = np.concatenate(chunks) * float(CFG["volume_gain"])
    audio = np.concatenate([np.zeros(2400), np.clip(audio, -1, 1), np.zeros(4800)])  # 0.1 s lead-in, 0.2 s tail
    buf = io.BytesIO()
    sf.write(buf, audio, 24000, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def robot(path, data=None, ctype="application/json", timeout=10):
    req = urllib.request.Request(CFG["robot_url"].rstrip("/") + path, data=data,
                                 headers={"Content-Type": ctype} if data is not None else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
    return json.loads(body) if body else None


def upload(name, wav):
    b = uuid.uuid4().hex
    body = (f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{name}\"\r\n"
            f"Content-Type: audio/wav\r\n\r\n").encode() + wav + f"\r\n--{b}--\r\n".encode()
    robot("/api/media/sounds/upload", body, f"multipart/form-data; boundary={b}", timeout=30)


clip_seconds = {}     # file name -> clip duration (s)


def wav_seconds(wav):
    import soundfile as sf
    info = sf.info(io.BytesIO(wav))
    return info.frames / float(info.samplerate)


def echo_mute(seconds):
    """Ask the conversation app to drop mic frames while the clip plays."""
    base = CFG.get("conversation_url") or re.sub(r":\d+/*$", "", CFG["robot_url"].rstrip("/")) + ":7860"
    req = urllib.request.Request(f"{base.rstrip('/')}/api/echo_mute?seconds={seconds:.2f}", data=b"", method="POST")
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            res = json.loads(r.read() or b"{}")
        if not res.get("ok"):
            log(f"echo mute not applied: {res}")
    except Exception as e:    # never block the announcement on this
        log(f"echo mute request failed: {e!r}")


def speak(text):
    say = spoken(text)
    name = "announce_" + hashlib.sha1(f"{CFG['voice']}|{CFG['speed']}|{CFG['volume_gain']}|{say}".encode()).hexdigest()[:12] + ".wav"
    files = (robot("/api/media/sounds") or {}).get("files", [])
    if name not in files:    # uploads live in the daemon's temp dir: gone after a daemon restart
        t0 = time.time()
        wav = render(say)
        clip_seconds[name] = wav_seconds(wav)
        upload(name, wav)
        log(f"rendered+uploaded {name} in {time.time() - t0:.1f}s")
    elif name not in clip_seconds:    # uploaded by an earlier announcer run: re-render locally for the length
        clip_seconds[name] = wav_seconds(render(say))
    deadline = time.time() + float(CFG["move_wait_max"])
    while time.time() < deadline:
        try:
            if not robot("/api/move/running"):
                break
        except Exception:
            break
        time.sleep(0.5)
    echo_mute(clip_seconds[name] + float(CFG["echo_mute_tail"]))
    robot("/api/media/play_sound", json.dumps({"file": name}).encode())


def worker():
    while True:
        kind, text = jobs.get()
        try:
            speak(text)
            remember(kind, text, "spoken")
            log(f"said [{kind}] {text}")
        except Exception as e:
            remember(kind, text, f"failed: {e}")
            log(f"FAILED [{kind}] {text}: {e!r}")


def submit(kind, key, text, force=False):
    now = time.time()
    if not force:
        if now < muted_until:
            return remember(kind, text, "muted")
        if in_quiet_hours():
            return remember(kind, text, "quiet hours")
        cd = float(CFG["cooldown_seconds"].get(kind, 60))
        if now - last_said.get(key, 0) < cd:
            return remember(kind, text, "cooldown")
        last_said[key] = now
    jobs.put((kind, text))


def handle_event(ev):
    kind = ev.get("kind")
    if kind not in CFG["events"]:
        return "ignored kind"
    t = ev.get("t")
    if isinstance(t, (int, float)) and time.time() - t > CFG["max_event_age"]:
        return "too old"
    p = phrase_for(ev)
    if not p:
        return "nothing to say"
    key, text = p
    if kind == "face":
        pending_person.clear()          # a name beats "someone"
        last_said["person"] = time.time()
    if kind == "person" and "face" in CFG["events"] and CFG["person_wait_for_face"] > 0:
        token = uuid.uuid4().hex
        pending_person[token] = time.time()

        def later():
            time.sleep(float(CFG["person_wait_for_face"]))
            if pending_person.pop(token, None) is not None:
                submit(kind, key, text)
        threading.Thread(target=later, daemon=True).start()
        return "queued (waiting for a face match)"
    submit(kind, key, text)
    return "queued"


# ------------------------------------------------------------------ http
class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, obj):
        b = json.dumps(obj, indent=1).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def do_GET(self):
        if self.path in ("/", "/status"):
            with log_lock:
                h = list(history)
            return self.send(200, {"robot_url": CFG["robot_url"], "events": CFG["events"], "quiet_hours": CFG["quiet_hours"],
                                   "muted_for_s": max(0, round(muted_until - time.time())),
                                   "in_quiet_hours": in_quiet_hours(), "history": h})
        if self.path == "/healthz":
            return self.send(200, {"ok": True})
        self.send(404, {"error": "not found"})

    def do_POST(self):
        global muted_until
        try:
            d = self.body()
        except Exception:
            return self.send(400, {"error": "bad JSON"})
        if self.path == "/webhook":
            return self.send(200, {"result": handle_event(d)})
        if self.path == "/say":
            if not str(d.get("text", "")).strip():
                return self.send(400, {"error": "text required"})
            submit("say", "say", str(d["text"])[:300], force=True)
            return self.send(200, {"result": "queued"})
        if self.path == "/mute":
            m = float(d.get("minutes", 60))
            muted_until = time.time() + m * 60 if m > 0 else 0
            return self.send(200, {"muted_for_s": max(0, round(muted_until - time.time()))})
        self.send(404, {"error": "not found"})


if __name__ == "__main__":
    threading.Thread(target=worker, daemon=True).start()
    if os.environ.get("WARMUP", "1") == "1":
        threading.Thread(target=lambda: render("Ready."), daemon=True).start()
    port = int(os.environ.get("PORT", "8090"))
    log(f"announcer on :{port} -> {CFG['robot_url']} events={CFG['events']}")
    ThreadingHTTPServer(("", port), H).serve_forever()
