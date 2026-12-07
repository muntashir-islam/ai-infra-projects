#!/usr/bin/env bash
# Stop the stack. The hf-cache volume (shared with project 002) is kept.
ENGINE="${ENGINE:-podman}"
"$ENGINE" rm -f sglang-ui sglang
"$ENGINE" network rm sglang-chat 2>/dev/null || true
