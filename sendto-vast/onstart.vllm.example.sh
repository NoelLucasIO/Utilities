#!/usr/bin/env bash
# Example onstart: stand up an OpenAI-compatible vLLM endpoint on :8000.
# Point [instance].onstart at this file.
# Listens on localhost only (use ssh -L 8000:localhost:8000) unless VLLM_API_KEY is set
# via [instance].env; then add  ports = ["-p","8000:8000"]  to expose it.
# Weights: pulled from HuggingFace on boot. Set HF_TOKEN via [instance].env for gated models.
set -euo pipefail

MODEL="${MODEL:-Qwen/Qwen2.5-7B-Instruct}"
# vLLM reads VLLM_API_KEY from the environment itself.
HOST=127.0.0.1
[ -n "${VLLM_API_KEY:-}" ] && HOST=0.0.0.0

pip install --no-cache-dir vllm >/var/log/vllm-install.log 2>&1

python -m vllm.entrypoints.openai.api_server \
  --model "$MODEL" \
  --host "$HOST" --port 8000 \
  --gpu-memory-utilization 0.92 \
  >/var/log/vllm.log 2>&1 &

echo "vLLM starting for $MODEL on :8000  (tail /var/log/vllm.log)"
