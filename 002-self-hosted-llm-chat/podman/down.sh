#!/usr/bin/env bash
# Stop the stack. The hf-cache volume is kept so the model is not downloaded again;
# remove it with: podman volume rm hf-cache
ENGINE="${ENGINE:-podman}"
"$ENGINE" rm -f llm-ui llm-vllm
"$ENGINE" network rm llm-chat 2>/dev/null || true
