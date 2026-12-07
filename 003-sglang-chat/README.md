# 003: Serving the same chat app with SGLang, and benchmarking it against vLLM

Project [002](../002-self-hosted-llm-chat) served a chat app with **vLLM**. This project swaps the
engine for **[SGLang](https://github.com/sgl-project/sglang)** and keeps the rest: the same model
and the same Podman → Compose → Helm path. It has its own restyled chat UI, **SGLang Chat**. A
small benchmark tool then compares the two engines on the same hardware.

![SGLang Chat running on Kubernetes](docs/sglang-chat-ui.png)

*SGLang Chat on Kubernetes: the header shows the engine and its settings, and each reply lists
its token count, speed and time to first token (about 5 tokens/s on a 2-vCPU node).*

Swapping the engine works because both expose an **OpenAI-compatible API**. Project 002's UI ran
against SGLang without a single change; this project's UI uses the same three calls (`/health`,
`/v1/models`, `/v1/chat/completions`) and works against vLLM too.

```
 browser ──► ui (SGLang Chat, :8501) ──► sglang :30000  ── OpenAI API ──  same calls as vLLM :8000
                                           │
                                 model cache (Hugging Face)
```

## Contents

- [Why SGLang](#why-sglang)
- [The chat UI](#the-chat-ui)
- [Results: SGLang vs vLLM](#results-sglang-vs-vllm)
- [Option A: Podman script](#option-a-podman-script)
- [Option B: Docker Compose](#option-b-docker-compose)
- [Option C: Kubernetes with Helm](#option-c-kubernetes-with-helm)
- [Running on an NVIDIA GPU](#running-on-an-nvidia-gpu)
- [The benchmark tool](#the-benchmark-tool)
- [Configuration reference](#configuration-reference)
- [Troubleshooting](#troubleshooting)
- [Lessons learned](#lessons-learned)

## Why SGLang

SGLang and vLLM are the two most widely used open-source LLM serving engines. Both do continuous
batching and paged KV caches. SGLang's best-known feature is **RadixAttention**: it keeps the KV
cache of earlier prompts in a radix tree and reuses shared prefixes across requests. That helps
a lot with chat history, few-shot prompts and agents that resend the same system prompt.

Here both run on the **CPU** inside Linux VMs on an Apple M1 Max, because containers on macOS
cannot reach the Apple GPU. Both publish official arm64 CPU images:

| | vLLM (project 002) | SGLang (this project) |
|---|---|---|
| Image | `vllm/vllm-openai-cpu:v0.34.0-arm64` | `lmsysorg/sglang:v1.0.0-arm64-cpu` |
| Image size | ~4.0 GB | ~4.3 GB |
| Model | Qwen2.5-0.5B-Instruct, float16 | same |
| API port | 8000 | 30000 |
| Health endpoint | `/health` | `/health` |

## The chat UI

[`ui/`](ui) is a Streamlit app with a dark, orange-accented theme ([`ui/.streamlit/config.toml`](ui/.streamlit/config.toml)):

- **A header card** shows live status and what is serving the model, e.g.
  `● Online · SGLang 1.0.0 · Qwen2.5-0.5B-Instruct · CPU · float16 · 4k context · 32k KV pool`.
  The UI reads SGLang's `/server_info` for these details. Pointed at vLLM, it detects the engine
  through `/version` instead.
- **An empty state** with clickable example prompts, so a new chat starts with one click.
- **Stats under every reply**: tokens, tokens/s and time to first token, measured from the stream.
- **A sidebar in sections**: Connection (status, endpoint, refresh), Generation (model,
  temperature, max tokens, system prompt), and Session (message count, new chat).

It's configured with the same environment variables as project 002's UI: `LLM_API_URL`,
`LLM_API_KEY` and `SYSTEM_PROMPT`. The image is `localhost/sglang-chat-ui:0.1.0`.

## Results: SGLang vs vLLM

Same 6-vCPU / 6 GiB Podman VM on an M1 Max, same model (float16), 128-token replies, greedy
decoding with `ignore_eos` so both engines generate exactly the same number of tokens. Measured
with [`bench/bench.py`](bench/bench.py); raw numbers are in [`bench/results/`](bench/results).

| | vLLM 0.34 | SGLang 1.0.0 |
|---|---|---|
| Startup (model already cached) | 75 s | **35 s** |
| Time to first token, 1 user | **0.09 s** | 0.19 s |
| Tokens/s, 1 user | **44.3** | 12.6 |
| Time to first token, 4 users (p50) | **0.30 s** | 0.53 s |
| Total tokens/s, 4 users | **155.2** | 41.6 |
| Batching gain (4 users vs 1) | 3.5× | 3.3× |

SGLang on Kubernetes (2-vCPU worker VM, 8 GiB):

| | 1 user | 4 users |
|---|---|---|
| Time to first token (p50) | 0.46 s | 0.95 s |
| Tokens/s per user | 5.3 | 5.0 |
| Total tokens/s | 5.2 | 19.3 |

It started in about 90 s (pod scheduled to Ready, model already cached on the node) and
allocated the full 32,768-token KV pool. Throughput follows the core count: 2 vCPUs give about
40% of what 6 vCPUs do.

**How to read this:**

- **On this CPU, vLLM is about 3.5× faster.** The M1 has no BF16 and no SVE instructions. SGLang's
  CPU kernels are tuned mainly for Intel Xeon (AMX) and Arm server chips (Neoverse) that have them.
  On those CPUs, or on a GPU, the comparison can look completely different, so rerun the benchmark
  on your own hardware before choosing.
- **Both batch well.** Four users at once get 3.3-3.5× the total throughput of one user, while
  each user's speed barely drops. That's continuous batching, the main reason to use a serving
  engine instead of a plain `transformers` loop.
- **SGLang starts twice as fast.** It doesn't compile the model at startup; vLLM warms up
  `torch.compile` graphs first.

## Option A: Podman script

```bash
cd 003-sglang-chat
./podman/up.sh
```

```
starting SGLang (Qwen/Qwen2.5-0.5B-Instruct) ...
waiting for SGLang to load the model (first run downloads it) ...
SGLang ready after ~35s, KV pool: 32768 tokens
starting UI ...
UI http://localhost:8501   API http://localhost:30000/v1
```

The script builds the UI image from [`ui/`](ui) if it's missing, and reuses project 002's `hf-cache`
volume, so a model downloaded there isn't downloaded again. It starts the UI only after SGLang is healthy, and prints the KV pool size
SGLang actually allocated (see [Lessons learned](#lessons-learned) for why that matters).

```bash
./podman/down.sh                  # stop; the model cache is kept
MODEL=Qwen/Qwen2.5-1.5B-Instruct MEMORY=6g ./podman/up.sh   # other settings
```

Only one engine fits in a 6 GiB VM at a time. Stop project 002's stack (`../002-self-hosted-llm-chat/podman/down.sh`)
before starting this one.

## Option B: Docker Compose

[`compose.yaml`](compose.yaml) runs the same two services and builds the UI from [`ui/`](ui).

```bash
cd 003-sglang-chat
docker compose up -d --build        # with Podman: podman compose up -d --build
docker compose ps                   # sglang: "health: starting", then "healthy"; ui starts after that
docker compose logs sglang | grep max_total_num_tokens    # the KV pool size it allocated
open http://localhost:8501
docker compose down                 # add -v to also delete the downloaded models
```

Settings come from the shell or a `.env` file next to `compose.yaml`: `MODEL`, `DTYPE`,
`CONTEXT_LENGTH`, `MAX_TOTAL_TOKENS`, `MEM_FRACTION`, `MEMORY`, `SGLANG_IMAGE`, `HF_TOKEN`,
`SYSTEM_PROMPT`. Compose needs Docker Desktop, the Docker Compose plugin, or (for `podman compose`)
a provider such as `brew install docker-compose`.

## Option C: Kubernetes with Helm

The chart is in [`chart/sglang-chat`](chart/sglang-chat). It has the same shape as project 002's:
an SGLang Deployment with a ClusterIP Service on port 30000, the UI Deployment with a NodePort
Service (30852, so it doesn't clash with 002's 30851), an optional PVC, an optional API key Secret,
and a `helm test`.

```bash
export KUBECONFIG=~/.kube/multipass-kubeadm.yaml     # your cluster
kubectl config current-context

# Only needed on a cluster without a registry: build the UI and copy it onto the node.
podman build -t localhost/sglang-chat-ui:0.1.0 ui
../002-self-hosted-llm-chat/scripts/load-image.sh localhost/sglang-chat-ui:0.1.0 k8s-worker1

helm upgrade --install sglang-chat chart/sglang-chat \
  --namespace sglang-chat --create-namespace \
  -f chart/values-multipass.yaml
kubectl -n sglang-chat rollout status deploy/sglang-chat-sglang --timeout=15m
helm test sglang-chat -n sglang-chat

kubectl -n sglang-chat port-forward svc/sglang-chat-ui 8503:80    # then open http://localhost:8503
# or use the NodePort: http://<node-ip>:30852

helm uninstall sglang-chat -n sglang-chat
```

[`chart/values-multipass.yaml`](chart/values-multipass.yaml) pins the pods to the 8 GiB worker and
reuses project 002's model cache on that node (`hostPath: /var/lib/llm-chat/hf-cache`).

What's specific to SGLang in the chart:

- **The launch command is a value** (`sglang.command`). The CPU images have no entrypoint and keep
  Python in `/opt/.venv`, which isn't on `PATH`; the CUDA image uses `python3`.
- **A memory limit is required.** SGLang reads the container's cgroup limit to size its memory
  pools, so the chart always sets `resources.limits.memory`.
- **The KV pool is pinned** with `memFractionStatic: 0.85` and `maxTotalTokens: 32768`.
- **The API key** is passed as `--api-key=$(SGLANG_API_KEY)` from a Secret; the UI gets the same key.

## Running on an NVIDIA GPU

Everything above is CPU-only. For an NVIDIA GPU machine there are ready-made overrides. They are
**not tested yet**: they were written ahead of moving to GPU hardware.

```bash
# Docker Compose (needs the NVIDIA driver + NVIDIA Container Toolkit)
docker compose -f compose.yaml -f compose.gpu.yaml up -d --build

# Kubernetes (needs the NVIDIA device plugin or GPU Operator)
helm upgrade --install sglang-chat chart/sglang-chat -n sglang-chat --create-namespace \
  -f chart/values-gpu.yaml
```

Both switch to the CUDA image `lmsysorg/sglang:v1.0.0-runtime`, use `--device cuda` and a 1.5B
model with an 8k context, and let SGLang size the KV cache from GPU memory (`--mem-fraction-static 0.85`).
The Helm values request `nvidia.com/gpu: 1` and tolerate the usual GPU node taint. Then rerun
the benchmark: on a GPU, expect hundreds to thousands of tokens/s.

## The benchmark tool

[`bench/bench.py`](bench/bench.py) works with any OpenAI-compatible server and needs only the
Python standard library.

```bash
python3 bench/bench.py --url http://localhost:30000 --label sglang --concurrency 1 4 8
python3 bench/bench.py --url http://localhost:8000  --label vllm   --json bench/results/vllm.json
```

For each concurrency level it sends `--requests` streaming requests (default 8), that many at a
time, and reports:

| Metric | Meaning |
|---|---|
| TTFT p50 / p95 | time to first token: how long until the user sees the answer start |
| tok/s per request | generation speed one user experiences |
| total tok/s | output tokens per second across all requests: the server's throughput |
| wall | time for the whole batch |

It sets `ignore_eos` and `temperature: 0`, so every engine generates exactly `--max-tokens`
tokens per reply and the comparison is fair.

## Configuration reference

| Setting | Podman script / Compose | Helm value | Default |
|---|---|---|---|
| Model | `MODEL` | `sglang.model` | `Qwen/Qwen2.5-0.5B-Instruct` |
| Precision | `DTYPE` | `sglang.dtype` | `float16` |
| Max context length | `CONTEXT_LENGTH` | `sglang.contextLength` | `4096` |
| KV pool size (tokens, all requests) | `MAX_TOTAL_TOKENS` | `sglang.maxTotalTokens` | `32768` |
| Memory share for weights + KV | `MEM_FRACTION` | `sglang.memFractionStatic` | `0.85` |
| Container memory limit | `MEMORY` | `sglang.resources.limits.memory` | `5g` / `6Gi` |
| Image | `SGLANG_IMAGE` | `sglang.image.repository` / `.tag` | `lmsysorg/sglang:v1.0.0-arm64-cpu` |
| Device | none (cpu) | `sglang.device` | `cpu` |
| Extra SGLang flags | none | `sglang.extraArgs` | `[]` |
| API key | none | `sglang.apiKey` / `sglang.existingApiKeySecret` | none |
| Model cache | volume `hf-cache` | `sglang.modelCache.type` | `emptyDir` |

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Startup log shows a tiny `max_total_num_tokens` (e.g. 224), and with several users the second one waits tens of seconds | The KV pool was sized from too little free memory. Keep `MEM_FRACTION`/`memFractionStatic` at 0.85 with `MAX_TOTAL_TOKENS` set, or raise the memory limit. `podman/up.sh` warns when the pool is smaller than one context. |
| `Loaded weights leave no GPU memory for the KV cache under --mem-fraction-static=...` | The fraction is too low for the memory limit (the message says "GPU" even on CPU). Raise it; the message prints the minimum. |
| `python3: not found` / container exits at once | The CPU image keeps Python in `/opt/.venv/bin/python`. Use the command from this project rather than `python3`. |
| `cannot import name 'ResponseFunctionShellToolCall'` in the logs | Harmless: SGLang disables its optional `/v1/responses` API. Chat completions work. |
| First request is slow (~6 s to first token), later ones are fast | One-time warm-up on the first request. `bench.py` sends a warm-up request first. |
| `exec format error` | Wrong architecture: `v1.0.0-arm64-cpu` on ARM, `v1.0.0-xeon` on Intel/AMD. |
| Browser can't open `http://192.168.x.x:30852` on macOS, but `curl` can | Allow the browser under **System Settings → Privacy & Security → Local Network**, or use `kubectl port-forward`. |

## Lessons learned

- **The OpenAI-compatible API makes engines interchangeable.** Project 002's UI image ran against
  SGLang without a single change, and the same benchmark script measures both engines.
- **SGLang sizes its KV pool from memory that is free at startup, and on CPU that is unpredictable.**
  It computes free memory as `cgroup memory.max − memory.current`, and `memory.current` includes the
  page cache of the model files it has just read. The same settings gave pools of 92k, 52k,
  31k and 224 tokens on different starts. With 224 tokens only one request fits, so concurrent
  users queue: time to first token went from 0.5 s to 33 s, and throughput didn't grow at all.
  The fix is a high `--mem-fraction-static` plus an explicit `--max-total-tokens` cap, which gave
  exactly 32,768 tokens on every start, and printing the pool size at startup so a bad start is
  visible.
- **A memory limit is part of the configuration, not just protection.** SGLang reads it to decide
  how much to allocate, so a pod without a limit would size itself from the whole node.
- **The benchmark shows what the logs don't.** Single-user tests looked fine with the 224-token pool.
  Only the concurrency test exposed the queueing, so always test with more than one user.
- **Hardware decides the winner.** On the M1's CPU vLLM is ~3.5× faster, but SGLang's CPU path
  targets chips with BF16/AMX. Measure on the hardware you'll actually run.
