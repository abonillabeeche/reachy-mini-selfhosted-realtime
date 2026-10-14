#!/usr/bin/env python3
"""Idempotently add a deterministic ENROLL router to huggingface_realtime.py.

Mirrors the existing identify router. Without this, the fast 7B narrates the
capture in text ("okay, I'm going to take a few pictures, look right at me,
3,2,1") instead of calling enroll_face -- and that narration self-echoes into
the vision router as a camera_vlm turn, so enrollment never runs and nothing is
saved. We force enroll_face and extract the name from the same utterance.
"""
import io
import sys

PATH = sys.argv[1] if len(sys.argv) > 1 else \
    "/venvs/apps_venv/lib/python3.12/site-packages/reachy_mini_conversation_app/huggingface_realtime.py"

with io.open(PATH, "r", encoding="utf-8") as f:
    src = f.read()

if "_ENROLL_INTENT_RE" in src:
    print("already patched (enroll router present) — no-op")
    sys.exit(0)

# This script layers on top of the deterministic IDENTIFY router (added to the
# deployed app in a prior session; see docs/11). If that router isn't present
# (e.g. a fresh vendored install where only the camera_vlm vision-router.patch
# has been applied), the anchors below won't match — skip gracefully rather than
# crash the installer. Regenerating the full vision-router.patch to include the
# identify + enroll routers is tracked as follow-up in docs/11.
if "_IDENTIFY_INTENT_RE" not in src:
    print("SKIP: identify router not present yet — enroll router needs it as an "
          "anchor. Apply/refresh the identify router first (see docs/11).")
    sys.exit(0)

orig = src

# 1) Regexes + config, inserted right after the identify regex block.
ANCHOR_RE = (
    "    | (?:what(?:'s|\\s+is)?\\s+my\\s+name)\n"
    "    \"\"\",\n"
    "    re.IGNORECASE | re.VERBOSE,\n"
    ")\n"
)
REGEX_BLOCK = ANCHOR_RE + '''
# Deterministic ENROLL router: "enroll me, I'm Alberto" / "remember my face".
# Without this the fast 7B narrates the capture in TEXT instead of calling
# enroll_face, and that narration self-echoes into the vision router as a
# camera_vlm turn -- so real enrollment NEVER runs and nothing is saved. We force
# enroll_face and, when present, extract the name from the same utterance. If no
# name is present we force with no name (the tool returns need_name and the LLM
# asks) and arm a short follow-up window so the next turn's name completes it.
_ENROLL_INTENT_RE = re.compile(
    r"""
      (?:enrol?l\\s+me)
    | (?:enrol?l\\s+my\\s+face)
    | (?:(?:remember|learn|save|register|memori[sz]e)\\s+my\\s+face)
    | (?:remember\\s+me\\s+as\\b)
    | (?:learn\\s+who\\s+i\\s+am)
    | (?:add\\s+me\\s+to\\s+(?:your\\s+)?(?:faces|memory))
    """,
    re.IGNORECASE | re.VERBOSE,
)
# Name cue -> capture the following token as the person's name.
_ENROLL_NAME_RE = re.compile(
    r"(?:i'?m|i\\s+am|my\\s+name(?:'s|\\s+is)|call\\s+me|remember\\s+me\\s+as|this\\s+is|it'?s|as)\\s+([a-z][a-z'\\u2019\\-]{1,30})",
    re.IGNORECASE,
)
# Words that can follow "I'm" but are NOT names (avoid enrolling "Ready"/"Here").
_ENROLL_NOT_A_NAME = frozenset({
    "ready", "done", "here", "good", "fine", "great", "not", "sure", "going",
    "gonna", "back", "sorry", "okay", "ok", "the", "a", "an", "your", "her",
    "his", "about", "trying", "just", "hello", "hi", "hey", "yes", "no",
})
# After a no-name enroll request, treat the next turn as the name if it arrives
# within this window (so "enroll me" -> "what's your name?" -> "Alberto" works).
_ENROLL_NAME_FOLLOWUP_S: Final[float] = float(os.environ.get("REACHY_ENROLL_NAME_FOLLOWUP_S", "20.0"))
'''
assert ANCHOR_RE in src, "identify regex anchor not found"
src = src.replace(ANCHOR_RE, REGEX_BLOCK, 1)

# 2) __init__ state.
ANCHOR_INIT = "        self._last_vision_forced_at: float = 0.0\n"
INIT_BLOCK = ANCHOR_INIT + (
    "        # ENROLL follow-up: >0 = time we forced a no-name enroll and are\n"
    "        # waiting for the user's name on the next turn (see _ENROLL_NAME_FOLLOWUP_S).\n"
    "        self._enroll_awaiting_name_at: float = 0.0\n"
)
assert ANCHOR_INIT in src, "init anchor not found"
src = src.replace(ANCHOR_INIT, INIT_BLOCK, 1)

# 3) staticmethods, after _is_identify_query.
ANCHOR_STATIC = (
    "    @staticmethod\n"
    "    def _is_identify_query(text: str | None) -> bool:\n"
    '        """Return True if the transcript reads like \'who am I / do you know me\'."""\n'
    "        return bool(text) and bool(_IDENTIFY_INTENT_RE.search(text))\n"
)
STATIC_BLOCK = ANCHOR_STATIC + '''
    @staticmethod
    def _is_enroll_query(text: str | None) -> bool:
        """Return True if the transcript reads like 'enroll me / remember my face'."""
        return bool(text) and bool(_ENROLL_INTENT_RE.search(text))

    @staticmethod
    def _extract_enroll_name(text: str | None) -> str | None:
        """Pull a name from an enroll utterance ("enroll me, I'm Alberto" -> Alberto)."""
        if not text:
            return None
        m = _ENROLL_NAME_RE.search(text)
        if not m:
            return None
        cand = m.group(1).strip(" '\\u2019-")
        if not cand or cand.lower() in _ENROLL_NOT_A_NAME:
            return None
        return cand[:1].upper() + cand[1:]

    @staticmethod
    def _bare_name(text: str | None) -> str | None:
        """A short all-alpha utterance is treated as a bare name (enroll follow-up)."""
        if not text:
            return None
        toks = [t for t in re.split(r"\\s+", text.strip().strip(".!?,")) if t]
        if not (1 <= len(toks) <= 2):
            return None
        if not all(t.replace("'", "").replace("\\u2019", "").replace("-", "").isalpha() for t in toks):
            return None
        if any(t.lower() in _ENROLL_NOT_A_NAME for t in toks):
            return None
        name = " ".join(toks)
        return name[:1].upper() + name[1:]
'''
assert ANCHOR_STATIC in src, "static-method anchor not found"
src = src.replace(ANCHOR_STATIC, STATIC_BLOCK, 1)

# 4) route method, after _route_identify_turn's forced-tool call.
ANCHOR_ROUTE = (
    '        await self._route_forced_tool(\n'
    '            tool_name="identify_face",\n'
    "            args={},\n"
    "            user_transcript=user_transcript,\n"
    "            play_filler=False,\n"
    "        )\n"
)
ROUTE_BLOCK = ANCHOR_ROUTE + '''
    async def _route_enroll_turn(self, user_transcript: str, name: str | None) -> None:
        """Force an enroll_face tool call for an 'enroll me' request.

        Same machinery as the vision/identify turns. Passes the extracted name
        when we have one; otherwise forces with no name (the tool asks) and the
        dispatch arms a follow-up window for the next turn.
        """
        await self._route_forced_tool(
            tool_name="enroll_face",
            args={"name": name} if name else {},
            user_transcript=user_transcript,
            play_filler=False,
        )
'''
assert ANCHOR_ROUTE in src, "route-method anchor not found"
src = src.replace(ANCHOR_ROUTE, ROUTE_BLOCK, 1)

# 5) dispatch: enroll checked BEFORE identify (most specific).
ANCHOR_DISPATCH = (
    "                        if _route_guards_ok and self._is_identify_query(transcript):\n"
    "                            if item_id is not None:\n"
    "                                self._vision_routed_item_ids.add(item_id)\n"
    "                            self._last_vision_forced_transcript = _norm\n"
    "                            self._last_vision_forced_at = _now\n"
    "                            await self._route_identify_turn(transcript)\n"
    "                            continue\n"
)
DISPATCH_BLOCK = '''                        # Enroll intent ("enroll me, I'm X") is checked FIRST and is
                        # the MOST specific -- otherwise the LLM narrates the capture
                        # and that narration self-routes to camera_vlm, so enrollment
                        # never actually runs.
                        if _route_guards_ok and self._is_enroll_query(transcript):
                            if item_id is not None:
                                self._vision_routed_item_ids.add(item_id)
                            self._last_vision_forced_transcript = _norm
                            self._last_vision_forced_at = _now
                            _enroll_name = self._extract_enroll_name(transcript)
                            self._enroll_awaiting_name_at = 0.0 if _enroll_name else _now
                            await self._route_enroll_turn(transcript, _enroll_name)
                            continue
                        # Enroll follow-up: we asked for a name last turn; take it now.
                        if (
                            _route_guards_ok
                            and self._enroll_awaiting_name_at
                            and (_now - self._enroll_awaiting_name_at) < _ENROLL_NAME_FOLLOWUP_S
                        ):
                            _fname = self._extract_enroll_name(transcript) or self._bare_name(transcript)
                            if _fname:
                                if item_id is not None:
                                    self._vision_routed_item_ids.add(item_id)
                                self._last_vision_forced_transcript = _norm
                                self._last_vision_forced_at = _now
                                self._enroll_awaiting_name_at = 0.0
                                await self._route_enroll_turn(transcript, _fname)
                                continue
''' + ANCHOR_DISPATCH
assert ANCHOR_DISPATCH in src, "dispatch anchor not found"
src = src.replace(ANCHOR_DISPATCH, DISPATCH_BLOCK, 1)

assert src != orig, "no changes applied"
with io.open(PATH, "w", encoding="utf-8") as f:
    f.write(src)
print("patched OK:", PATH)
