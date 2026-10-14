#!/usr/bin/env bash
set -euo pipefail

export PYTHONUSERBASE=/pip-site
export PATH=/pip-site/bin:${PATH}
export HF_HOME=/hf-cache
# hf-transfer + Xet CAS backend returns 401s for public models in this env;
# use the classic download path (same issue seen on the GB10 build).
export HF_HUB_ENABLE_HF_TRANSFER=0
export HF_HUB_DISABLE_XET=1
pip uninstall -y hf-xet 2>/dev/null || true

# The dustynv base pins pip to the Jetson wheel index (jetson.webredirect.org),
# which is unreachable from this cluster's network (connection timeout, not
# just slow) — every resolution wasted minutes timing out against it before
# falling back. Force PyPI as the primary index instead; nothing installed
# below needs Jetson-specific wheels (torch stays on the base image's build).
export PIP_INDEX_URL="https://pypi.org/simple"
export PIP_EXTRA_INDEX_URL="https://pypi.org/simple ${PIP_EXTRA_INDEX_URL:-}"

# Runtime deps for audio codecs; skip if already present.
if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v espeak-ng >/dev/null 2>&1; then
  apt-get update
  apt-get install -y --no-install-recommends ffmpeg libsndfile1 portaudio19-dev espeak-ng
fi

# First-run install persists to /pip-site (hostPath); marker lets us bump.
#
# AGX Orin is Tegra sm_87 (Ampere). Unlike the GB10 Blackwell build, we do NOT
# pip-install torch here: the dustynv/l4t-pytorch base already ships torch +
# torchaudio + torchvision built for Jetson/L4T (tegra CUDA). Standard PyPI
# aarch64 wheels are built for server GPUs and lack the tegra CUDA build, so we
# rely on the base image's torch and only add the app-level deps.
#
# speech-to-speech unconditionally depends on faster-qwen3-tts[ggml] on Linux
# (not an optional extra), which pulls in qwentts-cpp-python — that package's
# only wheels are tagged manylinux_2_39 (glibc >=2.39); this base image is
# Ubuntu 22.04 / glibc 2.35, so pip can never satisfy it ("from versions:
# none"). We only use --tts kokoro at runtime anyway, so install
# speech-to-speech with --no-deps and bring in just the deps it actually
# needs, skipping the qwen3-tts branch entirely.
#
# transformers pin: speech-to-speech's own floor (>=5.15.1,<6) hard-gates its
# torch backend on torch>=2.5 (is_torch_available() returns False below that),
# and 5.x's model-loading path unconditionally imports torch.distributed.
# tensor.DTensor (added in torch>=2.5) even for a plain single-GPU encoder —
# both break on this base image's Tegra/CUDA torch 2.4.0 build (no newer
# dustynv/l4t-pytorch tag exists for this JetPack version to upgrade to). We
# only need transformers for Kokoro's CustomAlbert component, and kokoro
# itself pins no transformers version, so use the last 4.x release instead —
# predates that 5.x refactor entirely, works fine with torch 2.4.0.
INSTALL_MARK=/pip-site/.installed_agx_v3
if [ ! -f "$INSTALL_MARK" ]; then
  rm -rf /pip-site/bin /pip-site/lib /pip-site/lib64 2>/dev/null || true
  pip install --user --no-cache-dir --no-deps \
    "speech-to-speech @ git+https://github.com/huggingface/speech-to-speech.git"
  pip install --user --no-cache-dir \
    fastapi "huggingface-hub>=0.34.0" "httpx>=0.28.0" "jsonschema>=4.0" \
    "nltk==3.10.0" "numpy>=1.26.0" "openai==2.28.0" "onnxruntime>=1.17.0" \
    "pillow>=10.0.0" "pydantic>=2.0" "rich>=13.0" "scipy>=1.10.0" \
    "sounddevice>=0.5.0" "transformers==4.57.6" "uvicorn>=0.30.0" \
    "websockets>=12.0" "nano-parakeet>=0.2.0" "librosa==0.11.0" \
    "lingua-language-detector>=2.0.2" \
    "hf-transfer" "kokoro>=0.9.2" "soundfile"
  touch "$INSTALL_MARK"
fi

# Sanity: confirm torch sees the Tegra GPU before launching the pipeline.
python3 -c "import torch; print('torch', torch.__version__, 'cuda', torch.cuda.is_available(), torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'NO-CUDA')"

# speech-to-speech's Kokoro handler auto-switches TTS voice/accent to match
# whatever language it detects each turn (e.g. English -> Italian if a turn is
# mis-detected) -- see docs/07-troubleshooting.md "goes full Italian". We want
# Reachy locked to one English voice always; runs on every start (not gated by
# INSTALL_MARK) so it re-applies even after a from-scratch reinstall, and is
# idempotent (the target string only exists pre-patch).
KOKORO_HANDLER=/pip-site/lib/python3.10/site-packages/speech_to_speech/TTS/kokoro_handler.py
if [ -f "$KOKORO_HANDLER" ] && grep -q 'new_lang_code = WHISPER_LANGUAGE_TO_KOKORO_LANG.get(language_code, self.lang_code)' "$KOKORO_HANDLER"; then
  python3 - "$KOKORO_HANDLER" <<'PYEOF'
import re
import sys

path = sys.argv[1]
src = open(path).read()
# The two call sites (_process_mlx, _process_kokoro) indent this line
# differently (one's nested inside a `with` block) -- capture and reuse each
# site's own indentation rather than hardcoding it, or the other site ends up
# with mismatched (syntax-breaking) indentation.
pattern = re.compile(
    r"^([ \t]+)new_lang_code = WHISPER_LANGUAGE_TO_KOKORO_LANG\.get\(language_code, self\.lang_code\)$",
    re.MULTILINE,
)


def _replace(m: "re.Match[str]") -> str:
    indent = m.group(1)
    return (
        f"{indent}new_lang_code = self.lang_code  # REACHY: English locked, auto voice-switch disabled\n"
        f"{indent}_detected_lang_code = WHISPER_LANGUAGE_TO_KOKORO_LANG.get(language_code, self.lang_code)\n"
        f"{indent}if _detected_lang_code != self.lang_code:\n"
        f"{indent}    logger.debug(\n"
        f'{indent}        f"Non-English speech detected (lang={{language_code}} -> kokoro={{_detected_lang_code}}); staying on {{self.lang_code}}"\n'
        f"{indent}    )"
    )


new_src, count = pattern.subn(_replace, src)
assert count == 2, f"expected 2 occurrences of the language-switch line, found {count}"
compile(new_src, path, "exec")  # fail loudly here, not at import time in the app
open(path, "w").write(new_src)
print(f"kokoro_handler.py: locked TTS to English at {count} call site(s)")
PYEOF
fi

# TTS: kokoro is pure-torch and portable (proven on the GB10 build). qwen3 TTS
# may work on sm_87 (Ampere) unlike Blackwell, but kokoro keeps this identical
# and dependency-light. Flip --tts if you want to try qwen3 later.
#
# CLI note (pinned git commit, not a release — this floats and *will* break
# again): `--mode realtime` -> `serve` subcommand, `--ws_host`/`--ws_port` ->
# `--host`/`--port`. The `openai-api` LLM backend name was removed; the
# `chat-completions` backend (any OpenAI-compatible /v1/chat/completions
# server, e.g. vLLM) reuses the `responses_api_*`-prefixed flags for its
# base_url/api_key (see arguments_classes/chat_completions_language_model_arguments.py).
#   LLM_BACKEND=chat-completions -> vLLM / any OpenAI /v1/chat/completions server (default)
#   LLM_BACKEND=responses-api    -> servers exposing /v1/responses
LLM_BACKEND="${LLM_BACKEND:-chat-completions}"
exec speech-to-speech serve \
  --host 0.0.0.0 \
  --port 8765 \
  --tts kokoro \
  --kokoro_voice "${KOKORO_VOICE:-af_heart}" \
  --llm_backend "$LLM_BACKEND" \
  --model_name "${LLM_MODEL:-deepseek-v4}" \
  --responses_api_base_url "${LLM_BASE_URL:-http://vllm.vllm.svc.cluster.local:8000/v1}" \
  --responses_api_api_key "${LLM_API_KEY:-EMPTY}"
