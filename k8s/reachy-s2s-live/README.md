# Live `reachy-s2s` snapshot (nvidia-dgx-orin cluster)

Point-in-time export of what's actually running, captured 2026-08-29. This is
**not** applied by any script in this repo — it documents the real deployment
so the next session (or `kubectl apply -f` in a pinch) doesn't have to
reverse-engineer it from scratch. See the "GPU cluster re-platformed" note in
`docs/09-infrastructure-and-runbook.md` for how this relates (or doesn't) to
`k8s/statefulset.yaml`.

- **Cluster:** `nvidia-dgx-orin` (Rancher-managed, 5 nodes: `agx-orin-1/2`,
  `jetson`, `nvidia-spark-1/2`). Kubeconfig: `~/claude/dgx-spark/nvidia-dgx-orin-kubeconfig.yaml`
  on the Mac (not in this repo — ask for it if missing).
- **Namespace:** `reachy-s2s`. Runs on the two `node.class=agx` nodes only
  (Jetson AGX Orin), never the DGX Spark nodes (those run vLLM).
- **`run.sh`** (mounted from the `s2s-entrypoint` ConfigMap) does a from-scratch
  `apt`+`pip` bootstrap on every pod (re)start — there's no baked image for
  this cluster (unlike `image/Dockerfile` in this repo, which targets a
  different, currently-unused single-node RKE2 deployment). `/pip-site` and
  `/hf-cache` are hostPath-persisted on `agx-orin-1` so a completed install
  survives restarts via the `INSTALL_MARK` version-guard — bump it whenever
  you change the pip install list.
- **LLM target:** `LLM_BASE_URL`/`LLM_MODEL` point at whatever vLLM currently
  serves on `10.0.0.12:30800` (see `vllm` namespace) — update both here and
  redeploy when the model changes (`kubectl -n reachy-s2s set env deployment/reachy-s2s LLM_MODEL=... LLM_BASE_URL=...`).

## Fixes baked into this `run.sh` (all found the hard way — see conversation history)

1. **Dead package index hang** — the `dustynv/l4t-pytorch` base's default pip
   index (`jetson.webredirect.org`) is unreachable from this cluster's
   network (connection timeout, not just slow); every install wasted minutes
   per package falling through to PyPI. Fixed with `PIP_INDEX_URL=https://pypi.org/simple`.
2. **`speech-to-speech`'s hard dependency on `faster-qwen3-tts[ggml]`** (Linux,
   unconditional) pulls in `qwentts-cpp-python`, whose only wheels require
   `manylinux_2_39` (glibc >=2.39) — this base image is Ubuntu 22.04/glibc
   2.35, so it can never resolve. We only use `--tts kokoro` anyway, so
   `speech-to-speech` installs with `--no-deps` and the actual runtime deps
   are listed explicitly, skipping that branch entirely.
3. **`transformers>=5.15.1`'s `torch>=2.5` gate** — breaks on this image's
   Tegra/CUDA torch 2.4.0 build (no newer `dustynv/l4t-pytorch` tag exists for
   this JetPack version). Kokoro only needs `transformers` for a basic
   `CustomAlbert` component and pins no version itself, so we install the
   last 4.x release (`4.57.6`) instead — predates the 5.x refactor, no gate.
4. **Pinned git commit's CLI churn** (not a tagged release — expect this to
   break again on a fresh install): `--mode realtime` → `serve` subcommand,
   `--ws_host`/`--ws_port` → `--host`/`--port`, `--llm_backend openai-api`
   removed in favor of `chat-completions` (reuses the `responses_api_*`
   flag names for base_url/api_key).
5. **`startupProbe`** (240 × 15s = 60 min) replaces what was a 900s
   `livenessProbe` with no startup grace — the from-scratch bootstrap was
   getting killed mid-install every restart, before `/pip-site` ever got a
   chance to populate, so it never once succeeded in ~14h/51 restarts.
6. **Kokoro auto language/voice switch disabled (2026-08-31)** —
   `speech_to_speech/TTS/kokoro_handler.py` normally re-detects the spoken
   language every turn and swaps Kokoro's whole voice/accent to match (see
   `docs/07-troubleshooting.md` "goes full Italian"); a Spanish utterance
   occasionally got mis-detected and answered in Italian. `run.sh` now
   regex-patches both call sites (`_process_mlx`, `_process_kokoro`) after
   install to lock `lang_code`/voice to the configured English one always,
   logging the detected language at `debug` instead of switching to it. Runs
   on every start (not gated by `INSTALL_MARK`) and is idempotent.

## Known cosmetic drift

The live Deployment's `mkdirs` init container has (harmless, unused) LLM_*
env vars on it — a side effect of an early `kubectl set env deployment/...`
that wasn't scoped to a specific container with `-c`. This snapshot's
`deployment.yaml` omits them since they don't do anything; not worth another
rollout to clean up live.
