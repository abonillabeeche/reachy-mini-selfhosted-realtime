#!/usr/bin/env bash
# Regenerate vision-filler.wav -- the short spoken "I'm looking" cue the vision
# router plays right after the shutter, while the (several-second) camera+VLM
# round-trip runs, so it isn't dead air.
#
# WHY CANNED (not LLM-spoken): the self-hosted s2s backend ignores per-response
# `instructions`/`conversation:"none"` overrides, so asking the LLM for a short
# "let me look" filler instead makes it fabricate a full (wrong) visual answer
# BEFORE the real VLM result is back -- the exact bug this replaces. A fixed clip
# can't hallucinate. The router plays it via the daemon media path AND extends the
# mic echo-gate to cover it, so it doesn't loop back in as a phantom user turn.
#
# Voice note: macOS `say` (Samantha) is NOT the robot's Kokoro af_heart voice, so
# the filler sounds slightly different from her answers. That's an accepted
# trade-off for a fixed, un-hallucinatable 1s cue; swap the voice/text below (or
# set REACHY_VISION_FILLER=0 on the robot to fall back to shutter-only) if the
# mismatch bothers you.
#
# Requires macOS (`say`, `afconvert`); `sox` optional (level trim). Run from
# anywhere:  bash robot/sounds/make_vision_filler.sh
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
VOICE="${REACHY_FILLER_VOICE:-Samantha}"
TEXT="${REACHY_FILLER_TEXT:-Let me take a look!}"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

say -v "$VOICE" -o "$TMP/f.aiff" "$TEXT"
# 48 kHz mono 16-bit WAV to match shutter.wav / the daemon audio sink.
afconvert -f WAVE -d LEI16@48000 -c 1 "$TMP/f.aiff" "$TMP/f48.wav"
if command -v sox >/dev/null 2>&1; then
  sox "$TMP/f48.wav" "$HERE/vision-filler.wav" gain -n -6
else
  cp "$TMP/f48.wav" "$HERE/vision-filler.wav"
fi

echo "wrote $HERE/vision-filler.wav"
