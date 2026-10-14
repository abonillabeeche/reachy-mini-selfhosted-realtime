#!/usr/bin/env bash
# Regenerate the guided-enrollment prompt WAVs into ./greetings/. These are the
# canned lines face_service.py speaks during a guided enroll ("look at me",
# "turn left", the 3-2-1 countdown, etc.). install-face-service.sh copies whatever
# is in ./greetings/ to the robot, so you normally only run this to re-voice the
# prompts — the committed WAVs already work.
#
# NOTE: manual enrollment itself is no longer a script — trigger it from the
# SwiftBar menu ("🙂 Enroll a face…") or `reachy enroll <name>`, which drive the
# robot's face service. This file only renders the audio assets.
#
# Uses macOS `say` -> 16-bit PCM WAV @22050 (matches say-reachy.sh / shutter.wav).
# Set VOICE=<name> to change the speaker (default Samantha).
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)/greetings"
mkdir -p "$DIR"
VOICE="${VOICE:-Samantha}"

# key (face_service PROMPT_WAVS key) -> phrase
declare -A P=(
  ["face_enroll_intro"]="Okay! I'm going to take a few pictures so I can remember you."
  ["face_enroll_front"]="Look right at me and hold still."
  ["face_enroll_left"]="Great. Now slowly turn your head to your left."
  ["face_enroll_right"]="And now to your right."
  ["face_enroll_countdown"]="Ready? Taking the picture in three... two... one."
  ["face_enroll_done"]="Got it! I'll remember your face now."
  ["face_enroll_noface"]="Hmm, I couldn't see your face clearly. Let's try that one again."
)

render() {  # render <outfile.wav> <text>
  local out="$1" text="$2" tmp
  tmp="$(mktemp -t facesay).aiff"
  say -v "$VOICE" -o "$tmp" "$text"
  afconvert -f WAVE -d LEI16@22050 "$tmp" "$out" >/dev/null
  rm -f "$tmp"
}

for key in "${!P[@]}"; do
  render "$DIR/$key.wav" "${P[$key]}"
  echo "rendered $key.wav"
done

# The shutter cue is shared with camera_vlm; copy it in so face_service uploads it too.
SHUTTER="$(cd "$(dirname "$0")/../sounds" 2>/dev/null && pwd)/shutter.wav"
[ -s "$SHUTTER" ] && cp "$SHUTTER" "$DIR/shutter.wav" && echo "copied shutter.wav"

echo "done -> $DIR"
echo "(install-face-service.sh copies these to the robot's ~/reachy-face/greetings/)"
