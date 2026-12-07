#!/usr/bin/env bash
# Phase 1: run the chat stack locally with Podman (works with Docker too: ENGINE=docker).
#   vllm  : official vLLM CPU image, OpenAI-compatible API on :8000
#   ui    : Streamlit chat UI on :8501, talks to http://vllm:8000 over the shared network
set -euo pipefail
cd "$(dirname "$0")/.."

ENGINE="${ENGINE:-podman}"
NET=llm-chat
MODEL="${MODEL:-Qwen/Qwen2.5-0.5B-Instruct}"
VLLM_IMAGE="${VLLM_IMAGE:-docker.io/vllm/vllm-openai-cpu:v0.34.0-arm64}"   # use the -x86_64 tag on Intel/AMD
UI_IMAGE="${UI_IMAGE:-localhost/llm-chat-ui:0.1.0}"
KV_CACHE_GIB="${KV_CACHE_GIB:-1}"
MAX_MODEL_LEN="${MAX_MODEL_LEN:-4096}"
# float16: Apple M1 (and many older CPUs) have no BF16 instructions, so the model default
# (bfloat16) falls back to a very slow matmul path; float32 doubles memory (OOM in 6 GiB).
# Use DTYPE=bfloat16 on CPUs with BF16 (Graviton 3+, Apple M2+, recent Xeon).

"$ENGINE" network exists "$NET" 2>/dev/null || "$ENGINE" network create "$NET" >/dev/null
"$ENGINE" volume inspect hf-cache >/dev/null 2>&1 || "$ENGINE" volume create hf-cache >/dev/null
"$ENGINE" image exists "$UI_IMAGE" 2>/dev/null || "$ENGINE" build -t "$UI_IMAGE" ui

"$ENGINE" rm -f llm-vllm llm-ui >/dev/null 2>&1 || true

echo "starting vLLM ($MODEL) ..."
"$ENGINE" run -d --name llm-vllm --network "$NET" -p 8000:8000 \
  -v hf-cache:/root/.cache/huggingface \
  -e VLLM_CPU_KVCACHE_SPACE="$KV_CACHE_GIB" \
  --shm-size 1g \
  "$VLLM_IMAGE" \
  --model "$MODEL" \
  --served-model-name "$MODEL" \
  --max-model-len "$MAX_MODEL_LEN" \
  --dtype "${DTYPE:-float16}" >/dev/null

echo "starting UI ..."
"$ENGINE" run -d --name llm-ui --network "$NET" -p 8501:8501 \
  -e LLM_API_URL=http://llm-vllm:8000 \
  "$UI_IMAGE" >/dev/null

echo "waiting for vLLM to load the model (first run downloads it) ..."
for i in $(seq 1 120); do
  if curl -sf localhost:8000/health >/dev/null; then
    echo "ready after ~$((i * 5))s:  UI http://localhost:8501   API http://localhost:8000/v1"
    exit 0
  fi
  if [ "$("$ENGINE" inspect -f '{{.State.Running}}' llm-vllm)" != "true" ]; then
    echo "vLLM exited; last logs:" >&2
    "$ENGINE" logs --tail 40 llm-vllm >&2
    exit 1
  fi
  sleep 5
done
echo "vLLM not healthy after 10 minutes; check: $ENGINE logs -f llm-vllm" >&2
exit 1
