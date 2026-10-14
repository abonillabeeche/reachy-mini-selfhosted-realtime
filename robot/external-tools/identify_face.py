"""identify_face tool: recognize the person Reachy is currently looking at.

Runs in the conversation-app venv (only httpx here — no cv2). Asks the local
face service (face_service.py, on localhost:9080) to recognize whoever is in
front of the camera, then returns the name so the LLM greets in its own voice.
No LLM vision, no matching in the model — recognition is deterministic (YuNet +
SFace on the robot).

DESIGN — delegate the capture to the service so it can VOTE over frames:
  Earlier this tool grabbed ONE JPEG from the app camera and sent it to the
  service. That single-frame path was unreliable in practice: the app frame is
  re-encoded / often downscaled (so the detected face fell under the service's
  IDENTIFY_MIN_FACE_W and was rejected), and a single frame can be blurred or
  off-angle. The SwiftBar `reachy identify` path, by contrast, worked well
  because it lets the service grab ~8 fresh full-resolution frames from its own
  camera consumer and vote across them. It also assumed the daemon "follow face"
  tracking kept the user centered — but tracking defaults OFF now, so that
  assumption no longer holds.

  So we now call /identify with NO image: the service grabs and votes over
  IDENTIFY_VOTE_N frames itself (identical to the proven SwiftBar path) and
  plays its own shutter cue. Costs ~1-1.5s but is far more reliable — recognition
  reliability beats shaving a fraction of a second here.

Config (env):
  FACE_SERVICE_URL         default http://localhost:9080
  FACE_IDENTIFY_TIMEOUT_S  default 20 (service grabs several frames)
"""
import logging
import os
from typing import Any, Dict

import httpx

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies

logger = logging.getLogger(__name__)

FACE_SERVICE_URL = os.environ.get("FACE_SERVICE_URL", "http://localhost:9080").rstrip("/")
# Service grabs + votes over ~8 fresh frames and may re-init its camera consumer
# (up to ~15s), so keep this generous — a too-tight timeout surfaces as a
# ReadTimeout mid-recognition.
FACE_TIMEOUT_S = float(os.environ.get("FACE_IDENTIFY_TIMEOUT_S", "30"))


class IdentifyFace(Tool):
    """Recognize who the robot is looking at (local face recognition)."""

    name = "identify_face"
    description = (
        "Recognize the person currently in front of the camera and return their name. "
        "Use this when the user asks 'who am I', 'do you know me', 'do you recognize me', "
        "or greets you ('hi Reachy', 'hello Reachy') and you should greet them back by name. "
        "Returns the enrolled name if known, or unknown. If unknown, offer to enroll them. "
        "To LEARN a new face use enroll_face instead."
    )
    parameters_schema = {"type": "object", "properties": {}}

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> Dict[str, Any]:
        if not deps.camera_enabled:
            return {"error": "Camera is disabled"}
        logger.info("Tool call: identify_face")

        # No image_b64: let the service grab + vote over its own fresh full-res
        # frames (the reliable SwiftBar path) and play its own shutter cue.
        try:
            async with httpx.AsyncClient(timeout=FACE_TIMEOUT_S) as client:
                r = await client.post(f"{FACE_SERVICE_URL}/identify", json={})
                r.raise_for_status()
                data = r.json()
        except Exception as e:
            logger.exception("identify_face request failed")
            return {"error": f"face service request failed: {type(e).__name__}: {e}"}

        name = data.get("name")
        if name:
            return {"recognized": True, "name": name, "score": data.get("score")}
        return {
            "recognized": False,
            "message": "I don't recognize this person. Offer to enroll them with enroll_face.",
        }
