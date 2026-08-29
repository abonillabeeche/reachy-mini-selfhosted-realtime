"""camera_vlm tool: capture a frame, ask a separate vision model about it, return text.

Named camera_vlm (not camera) because app >=1.0.0 ships a built-in `camera`
tool that returns the raw JPEG to the chat LLM directly -- that requires the
chat LLM itself to be vision-capable, which the self-hosted text LLM (vLLM,
chat-completions backend) is not. This tool instead sends the frame to a
separate vision model over an OpenAI-compatible /chat/completions endpoint
(REACHY_VLM_BASE_URL / REACHY_VLM_MODEL) and returns its text description, so
the main conversational LLM stays text-only and just speaks the description.
"""

import base64
import logging
import os
from typing import Any, Dict

import httpx

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies


logger = logging.getLogger(__name__)

# No default endpoint -- the old Ollama VLM (10.0.0.12:31434, qwen2.5vl:7b) is
# gone with the cluster re-platform. Set both explicitly once a vision model
# is deployed; until then this tool fails fast with a clear error instead of
# timing out against a dead address.
VLM_BASE_URL = os.environ.get("REACHY_VLM_BASE_URL")
VLM_MODEL = os.environ.get("REACHY_VLM_MODEL")
VLM_TIMEOUT_S = float(os.environ.get("REACHY_VLM_TIMEOUT_S", "90"))
VLM_MAX_TOKENS = int(os.environ.get("REACHY_VLM_MAX_TOKENS", "220"))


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

        jpeg_bytes = deps.reachy_mini.media.get_frame_jpeg()
        if jpeg_bytes is None:
            return {"error": "No frame available"}

        b64 = base64.b64encode(jpeg_bytes).decode("utf-8")

        payload = {
            "model": VLM_MODEL,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": question},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                        },
                    ],
                }
            ],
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
