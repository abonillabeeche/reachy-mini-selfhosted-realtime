"""enroll_face tool: learn a new person's face ("Hey Reachy, enroll me!").

Runs in the conversation-app venv (only httpx here — no cv2). Delegates the
guided multi-pose capture to the local face service (face_service.py, daemon
venv), which speaks canned prompts, runs a 3..2..1 countdown so the head is
still for each shot, captures front/left/right poses, stores them in
known_faces.npz, and best-effort mirrors them to Qdrant.

The service call blocks for the whole guided sequence (~15-25s), so the LLM
should acknowledge first ("Okay, hold still...") — the service also speaks its
own prompts. If no name is given, ask for it rather than guessing.

Config (env):
  FACE_SERVICE_URL   default http://localhost:9080

Mic self-hearing during enrollment
----------------------------------
The face service speaks its prompts + a 3..2..1 countdown out the external DAC
while the conversation app's mic is still live, and this robot has no acoustic
echo cancellation on that speaker. Reachy therefore hears her OWN enrollment
narration ("...taking the picture in 3, 2, 1"), the STT transcribes it as a
user turn, and the deterministic vision router fires camera_vlm on it — so she
"describes the picture she just took" mid-enrollment. To stop that at the
source we gate the XMOS capture off (ALSA ``amixer``, the same mechanism as
``reachy mic off``) for the whole guided sequence and restore it in a finally.
"""
import asyncio
import logging
import os
from typing import Any, Dict

import httpx

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies

logger = logging.getLogger(__name__)

FACE_SERVICE_URL = os.environ.get("FACE_SERVICE_URL", "http://localhost:9080").rstrip("/")
# Guided capture is several poses × (speak + countdown + grab). Measured ~60-65s
# end to end, so the timeout MUST comfortably exceed that — if the tool gives up
# before the service finishes, the LLM speaks a "let's try again" over the tail of
# the service's own prompts (two voices), the enrollment is falsely reported as
# failed even though it saved, and the service hits a BrokenPipe writing back.
FACE_TIMEOUT_S = float(os.environ.get("FACE_ENROLL_TIMEOUT_S", "120"))

# ALSA capture gate (matches the mac `reachy mic on|off` path): mute the XMOS
# mic for the duration of the guided capture so the app doesn't transcribe
# Reachy's own spoken prompts / countdown / shutter.
_MIC_CARD = os.environ.get("REACHY_MIC_CARD", "0")
_MIC_CONTROLS = tuple(
    c.strip() for c in os.environ.get("REACHY_MIC_CONTROLS", "Headset,0;Headset,1").split(";") if c.strip()
)
# Small settle before reopening the mic so the tail of the last prompt / shutter
# reverb isn't captured the instant capture is restored.
_MIC_REOPEN_DELAY_S = float(os.environ.get("REACHY_MIC_REOPEN_DELAY_S", "0.6"))


async def _set_mic_capture(enabled: bool) -> bool:
    """Enable/disable XMOS mic capture via amixer. Returns True if all sets ran ok."""
    verb = "cap" if enabled else "nocap"
    ok = True
    for ctrl in _MIC_CONTROLS:
        try:
            proc = await asyncio.create_subprocess_exec(
                "amixer", "-c", _MIC_CARD, "sset", ctrl, verb,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            rc = await proc.wait()
            ok = ok and rc == 0
        except Exception:
            logger.exception("amixer %s %s failed", ctrl, verb)
            ok = False
    return ok


class EnrollFace(Tool):
    """Learn/enroll the current person's face so it can be recognized later."""

    name = "enroll_face"
    description = (
        "Enroll (learn) the face of the person in front of the camera so you can "
        "recognize them by name later. Use when the user says 'enroll me', 'remember "
        "my face', 'learn my face', or 'this is <name>'. Pass the person's name in the "
        "'name' argument (extract it from what they said, e.g. \"enroll me, I'm Alberto\" "
        "-> name='Alberto'). If you don't know their name yet, ASK for it first and do "
        "not call this tool until you have it. The tool runs a short guided photo "
        "session (it speaks its own 'look at me / turn left / turn right' prompts with a "
        "3-2-1 countdown), so just tell the user to hold still while it works."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "The name to enroll this person under.",
            },
        },
        "required": ["name"],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> Dict[str, Any]:
        name = (kwargs.get("name") or "").strip()
        if not name:
            return {
                "need_name": True,
                "message": "Ask the user for their name, then call enroll_face again with it.",
            }
        if not deps.camera_enabled:
            return {"error": "Camera is disabled"}

        logger.info("Tool call: enroll_face name=%s", name)
        # Mute the mic for the whole guided sequence so Reachy doesn't hear (and
        # act on) her own spoken prompts / countdown. Best-effort: if the gate
        # can't be set we still enroll — worst case is the pre-existing echo.
        mic_muted = await _set_mic_capture(False)
        if mic_muted:
            logger.info("enroll_face: muted mic for guided capture")
        else:
            logger.warning("enroll_face: could not mute mic; proceeding anyway")
        try:
            async with httpx.AsyncClient(timeout=FACE_TIMEOUT_S) as client:
                r = await client.post(f"{FACE_SERVICE_URL}/enroll", json={"name": name})
                r.raise_for_status()
                data = r.json()
        except Exception as e:
            logger.exception("enroll_face request failed")
            return {"error": f"face service request failed: {type(e).__name__}: {e}"}
        finally:
            if mic_muted:
                await asyncio.sleep(_MIC_REOPEN_DELAY_S)
                await _set_mic_capture(True)
                logger.info("enroll_face: mic unmuted")

        if data.get("error"):
            return {
                "enrolled": False,
                "message": f"Enrollment didn't capture a clear face ({data['error']}). "
                           "Ask them to face the camera in good light and try again.",
                "detail": data,
            }
        return {
            "enrolled": True,
            "name": data.get("enrolled", name),
            "samples": data.get("accepted"),
            "message": f"Enrolled {name}. Greet them and confirm you'll remember them.",
        }
