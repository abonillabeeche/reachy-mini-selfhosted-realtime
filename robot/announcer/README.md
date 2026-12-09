# Reachy announcer

Reachy Mini says out loud what a webhook event reports, for example the events of
[Garage Heimdall](https://github.com/abonillabeeche/garage-heimdall):

| Event | Reachy says |
|---|---|
| door opened / closed | "The garage door is opening." / "The garage door is closing." |
| vehicle arrived / left | "The pickup just arrived." / "… just left." |
| face recognized | "Sam is in the garage." |
| person (no face match within 6 s) | "Someone is in the garage." |
| pet | "Looks like Whiskers is in the garage." / "There is a cat in the garage." |

Heimdall's **Send test** button (Settings → Notifications) is spoken as "This is a test announcement from Garage Heimdall.". "Door state learned" (startup), "… is home" (first seen at startup), `absent` and `capture` are not spoken.

## How it works

1. Heimdall POSTs each event to `/webhook`.
2. The event becomes a sentence. Per-subject cooldowns, quiet hours and mute apply.
3. [Kokoro](https://github.com/hexgrad/kokoro) renders it on CPU, in `af_heart`, the voice the conversation app uses (about 0.3 s per sentence on a 16-core CPU).
4. The WAV is uploaded to the robot daemon (`POST /api/media/sounds/upload`). The file name is a hash of the text, so each sentence is rendered once. Uploads live in the daemon's temp directory and are re-rendered after a daemon restart.
5. `POST /api/media/play_sound` plays it, after waiting (up to 10 s) for any running move (`/api/move/running`).
   Right before that, the announcer asks the conversation app to gate its microphone for the clip length plus `echo_mute_tail` (`POST :7860/api/echo_mute?seconds=N`, added by `robot/patches/console-echo-mute-endpoint.patch`). Daemon playback bypasses the app's echo gate, so without it the robot transcribes its own announcement as user speech. If the request fails, the clip still plays.

A person sighting is held for `person_wait_for_face` seconds: if a face match follows, Reachy says the name instead of "Someone".

## Run

```bash
podman build -t reachy-announcer -f Containerfile .
podman run -p 8090:8090 -v ./config.json:/config/announcer.json:ro -e TZ=America/New_York reachy-announcer
```

Then point Heimdall at it: **Settings → Notifications → Webhook URL** = `http://<host>:8090/webhook`, and tick the events to speak.

## Config (`$ANNOUNCER_CONFIG`, default `/config/announcer.json`)

| Key | Default | Meaning |
|---|---|---|
| `robot_url` | `http://reachy-mini.local:8000` | robot daemon |
| `voice`, `speed`, `volume_gain` | `af_heart`, 1.0, 1.0 | Kokoro voice |
| `events` | door, arrival, departure, person, pet, face | kinds to speak |
| `quiet_hours` | off | `"22:30-07:00"`, local time (`TZ`) |
| `cooldown_seconds` | door 0, arrival/departure 30, person 180, pet/face 300 | per kind and subject |
| `conversation_url` | robot_url host, port 7860 | conversation app, for the mic echo mute |
| `echo_mute_tail` | 3.0 | seconds of mic mute after the clip (speaker latency) |
| `pronounce` | `{}` | spoken spelling, e.g. `{"Mach-E": "Mack E"}` |
| `phrases` | see `announcer.py` | sentence templates |

## API

- `POST /webhook`: an event (`kind`, `text`, `person`, `pet` …)
- `POST /say {"text": "…"}`: speak now (ignores mute and quiet hours)
- `POST /mute {"minutes": 60}`: `0` unmutes
- `GET /`: settings, mute state and the last 50 announcements with their outcome (spoken, cooldown, quiet hours, muted, failed)
