#!/usr/bin/env bash
# Run the chat stack with SGLang as the engine, using Podman (or ENGINE=docker).
#   sglang : official SGLang CPU image, OpenAI-compatible API on :30000
#   ui     : the Streamlit UI from project 002 (unchanged), on :8501
set -euo pipefail
cd "$(dirname "$0")/.."

ENGINE="${ENGINE:-podman}"
NET=sglang-chat
MODEL="${MODEL:-Qwen/Qwen2.5-0.5B-Instruct}"
SGLANG_IMAGE="${SGLANG_IMAGE:-docker.io/lmsysorg/sglang:v1.0.0-arm64-cpu}"   # v1.0.0-xeon on Intel/AMD
UI_IMAGE="${UI_IMAGE:-localhost/llm-chat-ui:0.1.0}"
DTYPE="${DTYPE:-float16}"                 # M1 has no BF16; use bfloat16 on CPUs that do
CONTEXT_LENGTH="${CONTEXT_LENGTH:-4096}"
MAX_TOTAL_TOKENS="${MAX_TOTAL_TOKENS:-32768}"   # KV cache pool size, in tokens (shared by all requests)
# SGLang sizes its KV pool from memory that is free when it starts, and that includes the page
# cache of the model files it just read, so the result varies from start to start. A high
# fraction plus an explicit MAX_TOTAL_TOKENS cap gives a predictable pool.
MEM_FRACTION="${MEM_FRACTION:-0.85}"      # share of the memory limit for weights + KV cache
MEMORY="${MEMORY:-5g}"                    # container limit; SGLang sizes itself from it (cgroup memory.max)

"$ENGINE" network exists "$NET" 2>/dev/null || "$ENGINE" network create "$NET" >/dev/null
"$ENGINE" volume inspect hf-cache >/dev/null 2>&1 || "$ENGINE" volume create hf-cache >/dev/null
"$ENGINE" image exists "$UI_IMAGE" 2>/dev/null || "$ENGINE" build -t "$UI_IMAGE" ../002-self-hosted-llm-chat/ui

"$ENGINE" rm -f sglang sglang-ui >/dev/null 2>&1 || true

echo "starting SGLang ($MODEL) ..."
# The CPU image has no entrypoint and keeps Python in /opt/.venv (not on PATH).
"$ENGINE" run -d --name sglang --network "$NET" -p 30000:30000 \
  --memory "$MEMORY" --shm-size 1g \
  -v hf-cache:/root/.cache/huggingface \
  --entrypoint /opt/.venv/bin/python \
  "$SGLANG_IMAGE" -m sglang.launch_server \
  --model-path "$MODEL" \
  --device cpu \
  --dtype "$DTYPE" \
  --context-length "$CONTEXT_LENGTH" \
  --max-total-tokens "$MAX_TOTAL_TOKENS" \
  --mem-fraction-static "$MEM_FRACTION" \
  --host 0.0.0.0 --port 30000 >/dev/null

echo "waiting for SGLang to load the model (first run downloads it) ..."
for i in $(seq 1 120); do
  curl -sf localhost:30000/health >/dev/null && break
  if [ "$("$ENGINE" inspect -f '{{.State.Running}}' sglang)" != "true" ]; then
    echo "SGLang exited; last logs:" >&2
    "$ENGINE" logs --tail 40 sglang >&2
    exit 1
  fi
  [ "$i" = 120 ] && { echo "SGLang not healthy after 10 minutes; check: $ENGINE logs -f sglang" >&2; exit 1; }
  sleep 5
done

# Report the KV pool SGLang actually allocated; smaller than one full context means trouble.
POOL=$("$ENGINE" logs sglang 2>&1 | grep -oE 'max_total_num_tokens=[0-9]+' | tail -1 | cut -d= -f2)
echo "SGLang ready after ~$((i * 5))s, KV pool: ${POOL:-?} tokens"
if [ -n "$POOL" ] && [ "$POOL" -lt "$CONTEXT_LENGTH" ]; then
  echo "warning: KV pool is smaller than one $CONTEXT_LENGTH-token context; raise MEMORY or MEM_FRACTION" >&2
fi

# Start the UI only now, so it does not compete for memory while SGLang sizes its pools.
echo "starting UI ..."
"$ENGINE" run -d --name sglang-ui --network "$NET" -p 8501:8501 \
  -e LLM_API_URL=http://sglang:30000 \
  "$UI_IMAGE" >/dev/null
echo "UI http://localhost:8501   API http://localhost:30000/v1"
