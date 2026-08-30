#!/usr/bin/env bash
# Regenerate shutter.wav -- the analog camera sound played by camera_vlm.py at
# capture (so the user hears that the picture was actually taken).
#
# Source: BigSoundBank "Old camera trigger" (s3022, a vintage Flash Fex bulb
# camera). Licensed CC0 / public domain (https://bigsoundbank.com), free and
# royalty-free, no attribution required.
#
# We trim the ~2.5s clip to the ~1.8s of actual sound (trigger + flash), add
# short fades, downmix to 48 kHz mono 16-bit, and pull the level down to a
# modest ~-11 dBFS peak (an earlier tonal beep at -4 dBFS read as too loud).
#
# Requires ffmpeg + sox. Run from anywhere:  bash robot/sounds/fetch_shutter.sh
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SRC_URL="https://bigsoundbank.com/UPLOAD/mp3/3022.mp3"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

curl -sSL -A "Mozilla/5.0" "$SRC_URL" -o "$TMP/src.mp3"

ffmpeg -hide_banner -loglevel error -y -i "$TMP/src.mp3" \
  -ss 0.30 -t 1.80 \
  -af "afade=t=in:st=0:d=0.02,afade=t=out:st=1.62:d=0.18" \
  -ar 48000 -ac 1 -sample_fmt s16 "$TMP/trim.wav"

sox "$TMP/trim.wav" "$HERE/shutter.wav" gain -n -11

echo "wrote $HERE/shutter.wav"
