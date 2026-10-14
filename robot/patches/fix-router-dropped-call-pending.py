#!/usr/bin/env python3
"""Idempotently fix the "forced tool -> silence" bug in the router dedupe.

The identify/vision router forces one tool call per turn and DROPS any call the
s2s LLM makes for the same tool while the forced one is in flight. With the old
7B the LLM's speculative response was always cancelled before its call got
committed, so silently dropping it was safe. DeepSeek-V4-Flash is fast enough
that the speculative response COMPLETES first, committing its call to s2s
history -- the dropped call then never gets a function_call_output, and the
grounded reply is rejected with `function_call_output_pending`. Reachy says
nothing ("who am I?" -> silence, 2026-10-05).

Fix (reactive, so it never submits output for an uncommitted call -- that's
what produced invalid_conversation_item before): remember dropped call_ids;
on `function_call_output_pending`, answer them with the forced call's result
and let the sender worker retry response.create as a rejection.
"""
import io
import sys

PATH = sys.argv[1] if len(sys.argv) > 1 else \
    "/venvs/apps_venv/lib/python3.12/site-packages/reachy_mini_conversation_app/huggingface_realtime.py"

with io.open(PATH, "r", encoding="utf-8") as f:
    src = f.read()

if "_router_dropped_call_ids" in src:
    print("already patched (router dropped-call fix present) — no-op")
    sys.exit(0)

if "Router: dropping duplicate %s call_id=%s" not in src:
    print("SKIP: generic identify/vision router not present (see docs/11).")
    sys.exit(0)


def sub(old, new):
    global src
    n = src.count(old)
    if n != 1:
        sys.exit(f"anchor matched {n}x (expected 1): {old[:80]!r}")
    src = src.replace(old, new)


# 1) State.
sub(
    "        self._vision_route_forced_tool: str | None = None\n",
    "        self._vision_route_forced_tool: str | None = None\n"
    "        # LLM calls dropped as duplicates of the forced one, and the forced\n"
    "        # call's model-visible output (reused to answer them if s2s committed them).\n"
    "        self._router_dropped_call_ids: list[str] = []\n"
    "        self._router_last_forced_output: str | None = None\n",
)

# 2) Reset per forced turn.
sub(
    "        self._vision_route_forced_tool = tool_name\n",
    "        self._vision_route_forced_tool = tool_name\n"
    "        self._router_dropped_call_ids = []\n"
    "        self._router_last_forced_output = None\n",
)

# 3) Remember dropped duplicates.
sub(
    '                                "Router: dropping duplicate %s call_id=%s (forced call in flight)",\n'
    "                                tool_name,\n"
    "                                call_id,\n"
    "                            )\n"
    "                            continue\n",
    '                                "Router: dropping duplicate %s call_id=%s (forced call in flight)",\n'
    "                                tool_name,\n"
    "                                call_id,\n"
    "                            )\n"
    "                            self._router_dropped_call_ids.append(call_id)\n"
    "                            continue\n",
)

# 4) Remember the forced call's output.
sub(
    '                            "output": json.dumps(tool_result_for_model),\n'
    "                        },\n"
    "                    )\n"
    "                    model_result_submitted = True\n",
    '                            "output": json.dumps(tool_result_for_model),\n'
    "                        },\n"
    "                    )\n"
    "                    model_result_submitted = True\n"
    "                    if completed_tool.tool_name == self._vision_route_forced_tool:\n"
    "                        self._router_last_forced_output = json.dumps(tool_result_for_model)\n",
)

# 5) Flush helper.
sub(
    "    async def _handle_tool_result(self, completed_tool: ToolNotification) -> None:\n",
    "    async def _flush_router_dropped_calls(self) -> bool:\n"
    '        """Answer router-dropped duplicate calls that s2s committed to history.\n'
    "\n"
    "        Called only on function_call_output_pending, i.e. when s2s proves the\n"
    "        dropped calls are committed. Returns True if anything was submitted.\n"
    '        """\n'
    "        ids, self._router_dropped_call_ids = self._router_dropped_call_ids, []\n"
    "        if not ids or not self.connection:\n"
    "            return False\n"
    "        output = self._router_last_forced_output or json.dumps(\n"
    '            {"note": "Duplicate call; use the result of the identical call."}\n'
    "        )\n"
    "        for cid in ids:\n"
    "            await self.connection.conversation.item.create(\n"
    '                item={"type": "function_call_output", "call_id": cid, "output": output},\n'
    "            )\n"
    '            logger.info("Router: answered committed duplicate call_id=%s with forced result", cid)\n'
    "        return True\n"
    "\n"
    "    async def _handle_tool_result(self, completed_tool: ToolNotification) -> None:\n",
)

# 6) Error handler: treat pending-output as a retryable rejection after flushing.
sub(
    "                        if code == \"conversation_already_has_active_response\":\n",
    "                        _dup_flushed = False\n"
    "                        if code == \"function_call_output_pending\" and self._router_dropped_call_ids:\n"
    "                            _dup_flushed = await self._flush_router_dropped_calls()\n"
    "                        if _dup_flushed:\n"
    "                            # Sender worker sees a rejection and retries the grounded reply.\n"
    "                            self._last_response_rejected = True\n"
    "                            self._response_started_or_rejected_event.set()\n"
    "                        elif code == \"conversation_already_has_active_response\":\n",
)
sub(
    "                        if code not in (\n"
    '                            "input_audio_buffer_commit_empty",\n'
    '                            "conversation_already_has_active_response",\n'
    "                        ):\n",
    "                        if not _dup_flushed and code not in (\n"
    '                            "input_audio_buffer_commit_empty",\n'
    '                            "conversation_already_has_active_response",\n'
    "                        ):\n",
)

with io.open(PATH, "w", encoding="utf-8") as f:
    f.write(src)
print("patched: router dropped-call pending fix applied")
