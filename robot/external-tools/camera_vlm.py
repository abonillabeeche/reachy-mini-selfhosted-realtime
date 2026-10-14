"""camera_vlm tool: capture a frame, ask a separate vision model about it, return text.

Named camera_vlm (not camera) because app >=1.0.0 ships a built-in `camera`
tool that returns the raw JPEG to the chat LLM directly -- that requires the
chat LLM itself to be vision-capable, which the self-hosted text LLM (vLLM,
chat-completions backend) is not. This tool instead sends the frame to a
separate vision model over an OpenAI-compatible /chat/completions endpoint
(REACHY_VLM_BASE_URL / REACHY_VLM_MODEL) and returns its text description, so
the main conversational LLM stays text-only and just speaks the description.
"""

import asyncio
import base64
import logging
import os
from typing import Any, Dict

import httpx

from reachy_mini.utils import create_head_pose
from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies
from reachy_mini_conversation_app.dance_emotion_moves import GotoQueueMove


logger = logging.getLogger(__name__)

# No default endpoint -- the old Ollama VLM (10.0.0.12:31434, qwen2.5vl:7b) is
# gone with the cluster re-platform. Set both explicitly once a vision model
# is deployed; until then this tool fails fast with a clear error instead of
# timing out against a dead address.
VLM_BASE_URL = os.environ.get("REACHY_VLM_BASE_URL")
VLM_MODEL = os.environ.get("REACHY_VLM_MODEL")
VLM_TIMEOUT_S = float(os.environ.get("REACHY_VLM_TIMEOUT_S", "90"))
# LATENCY NOTE: the VLM generates at only ~10 tok/s, so the ~16s round-trip is
# mostly generation time -- a rich, multi-sentence description IS the cost. We
# keep the detailed answer on purpose (it's the point of the feature); the
# canned "let me take a look" filler covers the wait so it isn't dead air.
# If you ever want to trade detail for speed, lower REACHY_VLM_MAX_TOKENS and/or
# set REACHY_VLM_BREVITY_DIRECTIVE to a "be concise" instruction (default: none).
VLM_MAX_TOKENS = int(os.environ.get("REACHY_VLM_MAX_TOKENS", "220"))
# Optional text prepended to the question to steer answer length. Empty by
# default => full, detailed descriptions.
VLM_BREVITY_DIRECTIVE = os.environ.get("REACHY_VLM_BREVITY_DIRECTIVE", "")

# The VLM's own generic answer ("you're showing me something") when asked a
# bare user question like "what am I showing you" -- it correctly notices an
# object is present but doesn't commit to naming it. This is a VLM-side
# grounding gap, not the conversational 7B being vague: the 7B never sees the
# image and is deliberately told (profile.md) not to add detail beyond what
# this description gives. Push the VLM itself to name things concretely via a
# system message (kept separate from the user's question so it steers style
# without polluting what was actually asked).
VLM_SYSTEM_DIRECTIVE = os.environ.get(
    "REACHY_VLM_SYSTEM_DIRECTIVE",
    "You are the vision system for a robot. Look closely and identify the "
    "specific object(s) in view by name (e.g. 'a yellow tape measure', "
    "'a red coffee mug') -- never answer with just 'something' or 'an "
    "object'. If the person is holding an item up or pointing it at the "
    "camera, name that item first, then answer their question about it.",
)

# Face tracking centers tight on the nose, which frames close-up and often
# crops out anything below the shoulders (e.g. "what color are my pants" came
# back "I can't quite see your pants from here"). Before taking the photo,
# pause tracking and tilt to a fixed, wider framing angle so the shot is
# consistent regardless of where tracking last left the head (mid-scan,
# pitched way up at a standing user, etc.), then restore tracking after.
AIM_PITCH_DEG = 10.0  # degrees downward from level (20 -> 16 -> 10; repeatedly
# reported as "moving too much". 10 is a gentle nod that still drops the framing
# below the nose to catch the torso, without a big down/up sweep. If it starts
# cropping outfits again ("can't see your pants"), nudge back toward 14.
# Head-move duration for the aim-down and ease-back. Slowed 0.6 -> 0.85s so the
# motion reads as a calm, deliberate nod rather than a quick "scan" -- the
# spoken filler covers the extra time, and the ease-back overlaps the VLM
# request (see __call__) so it doesn't serialize ahead of the inference.
AIM_SETTLE_S = float(os.environ.get("REACHY_CAMERA_AIM_SETTLE_S", "0.85"))
# Extra dwell AFTER the aim move's commanded duration, before grabbing the
# frame, so the physical head has damped out its motion and the photo isn't
# captured mid-swing. Was a flat +0.2s, which left the shutter firing while the
# head was still settling -- the VLM flagged it ("not the clearest view"). The
# spoken filler ("let me look...") covers this dwell so it doesn't read as
# added latency. Only the capture waits this long; the ease-back keeps +0.2s.
AIM_CAPTURE_EXTRA_S = float(os.environ.get("REACHY_CAMERA_CAPTURE_EXTRA_S", "0.5"))

# Audible shutter "click" at the moment the frame is grabbed, so the user knows
# the picture was actually taken (the spoken filler alone read as guessing, not
# looking). Shipped by robot/install.sh to the path below; set REACHY_CAMERA_SHUTTER=0
# to disable. Played through the daemon (deps.reachy_mini.media.play_sound), which
# uploads the local file and plays it on the robot's speaker.
SHUTTER_SOUND_ENABLED = os.environ.get("REACHY_CAMERA_SHUTTER", "1") == "1"
SHUTTER_SOUND_PATH = os.environ.get(
    "REACHY_CAMERA_SHUTTER_WAV", "/opt/reachy-custom/sounds/shutter.wav"
)


class CameraVLM(Tool):
    """Take a picture with the camera and ask a question about it (uses a vision model)."""

    name = "camera_vlm"
    description = (
        "Take a picture with the camera and ask a vision model a question about what you see. "
        "Use this when the user asks what is in front of you, what they look like, what objects "
        "are visible, to read text, or to identify anything by sight."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "description": "The question to ask about the picture (natural language).",
            },
        },
        "required": ["question"],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> Dict[str, Any]:
        question = (kwargs.get("question") or "").strip()
        if not question:
            return {"error": "question must be a non-empty string"}

        logger.info("Tool call: camera_vlm question=%s", question[:120])

        if not VLM_BASE_URL or not VLM_MODEL:
            return {"error": "No vision model configured (set REACHY_VLM_BASE_URL and REACHY_VLM_MODEL)"}

        if not deps.camera_enabled:
            return {"error": "Camera is disabled"}

        tracking_was_active = True
        try:
            deps.reachy_mini.stop_head_tracking()
        except Exception:
            logger.debug("stop_head_tracking failed (tracking may not have been active)", exc_info=True)
            tracking_was_active = False

        try:
            pre_aim_head_pose = deps.reachy_mini.get_current_head_pose()
            head_joints, pre_aim_antennas = deps.reachy_mini.get_current_joint_positions()
            pre_aim_body_yaw = float(head_joints[0])
            aim_pose = create_head_pose(0, 0, 0, 0, AIM_PITCH_DEG, 0, degrees=True)
            deps.movement_manager.queue_move(
                GotoQueueMove(
                    target_head_pose=aim_pose,
                    start_head_pose=pre_aim_head_pose,
                    target_antennas=(0.0, 0.0),
                    start_antennas=(pre_aim_antennas[0], pre_aim_antennas[1]),
                    target_body_yaw=0.0,
                    start_body_yaw=pre_aim_body_yaw,
                    duration=AIM_SETTLE_S,
                )
            )
            # Wait the move duration PLUS a settle margin so the head is fully
            # stopped before the shutter fires (see AIM_CAPTURE_EXTRA_S).
            await asyncio.sleep(AIM_SETTLE_S + AIM_CAPTURE_EXTRA_S)

            jpeg_bytes = deps.reachy_mini.media.get_frame_jpeg()

            # Fire the shutter click right as we grab the frame -- non-blocking
            # (in a thread) so the upload+play round-trip doesn't delay the VLM
            # request kicked off just below.
            if jpeg_bytes is not None:
                self._play_shutter(deps)

            # Kick off the VLM request the instant we have the frame, so its
            # (multi-second) inference overlaps the ease-back move below instead
            # of running after it. Saves ~AIM_SETTLE_S of wall-clock per call.
            if jpeg_bytes is not None:
                vlm_task = asyncio.ensure_future(self._ask_vlm(jpeg_bytes, question))
        finally:
            # Ease back to wherever tracking had her before we took over, instead
            # of re-enabling tracking straight from the tilted-down aim pose --
            # otherwise tracking has to snap back to the face in one big jump,
            # which reads as an aggressive scan (reported directly: "after I ask
            # about my clothes, it scans a little too aggressive").
            try:
                head_joints_now, antennas_now = deps.reachy_mini.get_current_joint_positions()
                deps.movement_manager.queue_move(
                    GotoQueueMove(
                        target_head_pose=pre_aim_head_pose,
                        start_head_pose=deps.reachy_mini.get_current_head_pose(),
                        target_antennas=(pre_aim_antennas[0], pre_aim_antennas[1]),
                        start_antennas=(antennas_now[0], antennas_now[1]),
                        target_body_yaw=pre_aim_body_yaw,
                        start_body_yaw=float(head_joints_now[0]),
                        duration=AIM_SETTLE_S,
                    )
                )
                await asyncio.sleep(AIM_SETTLE_S + 0.2)
            except Exception:
                logger.warning("Failed to ease back from camera_vlm aim pose", exc_info=True)
            if tracking_was_active:
                try:
                    deps.reachy_mini.start_head_tracking()
                except Exception:
                    logger.warning("Failed to resume head tracking after camera_vlm", exc_info=True)

        if jpeg_bytes is None:
            return {"error": "No frame available"}

        # vlm_task was started right after capture (overlapping the ease-back).
        return await vlm_task

    def _play_shutter(self, deps: ToolDependencies) -> None:
        """Play the shutter click without blocking the capture path."""
        if not SHUTTER_SOUND_ENABLED:
            return

        def _play() -> None:
            try:
                deps.reachy_mini.media.play_sound(SHUTTER_SOUND_PATH)
            except Exception:
                logger.debug("shutter play_sound failed", exc_info=True)

        try:
            asyncio.get_running_loop().run_in_executor(None, _play)
        except Exception:
            logger.debug("failed to schedule shutter sound", exc_info=True)

    async def _ask_vlm(self, jpeg_bytes: bytes, question: str) -> Dict[str, Any]:
        """POST the frame + question to the vision model and return its description."""
        b64 = base64.b64encode(jpeg_bytes).decode("utf-8")

        messages = []
        if VLM_SYSTEM_DIRECTIVE:
            messages.append({"role": "system", "content": VLM_SYSTEM_DIRECTIVE})
        messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"{VLM_BREVITY_DIRECTIVE}{question}"},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                    },
                ],
            }
        )

        payload = {
            "model": VLM_MODEL,
            "messages": messages,
            "max_tokens": VLM_MAX_TOKENS,
            "stream": False,
        }

        try:
            async with httpx.AsyncClient(timeout=VLM_TIMEOUT_S) as client:
                r = await client.post(f"{VLM_BASE_URL}/chat/completions", json=payload)
                r.raise_for_status()
                data = r.json()
        except Exception as e:
            logger.exception("VLM request failed")
            return {"error": f"vision model request failed: {type(e).__name__}: {e}"}

        try:
            description = data["choices"][0]["message"]["content"].strip()
        except (KeyError, IndexError, TypeError) as e:
            logger.error("Unexpected VLM response shape: %s", data)
            return {"error": f"unexpected vision model response: {e}"}

        if not description:
            return {"error": "vision model returned empty description"}

        return {"description": description}
