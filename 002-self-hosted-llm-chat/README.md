# 002: Self-hosted LLM chat with vLLM: Podman, Docker Compose, Kubernetes + Helm

A private ChatGPT-style app on your own hardware. **vLLM** serves an open-weight model behind an
OpenAI-compatible API, and a small **Streamlit** UI chats with it. No API keys, no per-token
billing, and prompts never leave your machine.

![Chat UI running on Kubernetes](docs/chat-ui.png)

*The UI running on Kubernetes: the sidebar shows server health, the model served by vLLM, the
sampling controls, and live metrics for the last reply. This one took 0.4 s to the first token
and generated 10.1 tokens/s on a 2-vCPU node.*

Inspired by [this tech5ense project](https://www.tech5ense.com/p/devops-llm-ai-resume-project-for-beginners-ft-docker-kubernetes-vllm)
([original repo](https://github.com/vishakhasadhwani/llm-deployment-demo)), which runs vLLM on an
AWS GPU instance with Docker. This version is adapted to run **without a GPU**, splits the app
into two services, and adds the Kubernetes and Helm deployment that the original only mentions
in its title.

## Contents

- [How it works](#how-it-works)
- [Repository layout](#repository-layout)
- [Prerequisites](#prerequisites)
- [Option A: Podman script](#option-a-podman-script)
- [Option B: Docker Compose](#option-b-docker-compose)
- [Option C: Kubernetes with Helm](#option-c-kubernetes-with-helm)
- [Using the API directly](#using-the-api-directly)
- [Configuration reference](#configuration-reference)
- [Results](#results)
- [Troubleshooting](#troubleshooting)
- [Lessons learned](#lessons-learned)

## How it works

```
                 ┌──────────────────────────┐   OpenAI-compatible API   ┌──────────────────────────────┐
 browser ──────► │ ui  (Streamlit, :8501)   │ ────────────────────────► │ vllm  (vLLM server, :8000)   │
                 │ chat, model picker,      │  GET  /health             │ Qwen2.5-0.5B-Instruct        │
                 │ temperature, metrics     │  GET  /v1/models          │ float16, CPU backend         │
                 └──────────────────────────┘  POST /v1/chat/completions└──────────────┬───────────────┘
                                                (streaming)                           │
                                                                        model cache (Hugging Face)
```

- **vllm** runs the official `vllm/vllm-openai-cpu` image unchanged. It downloads the model from
  Hugging Face on first start, warms it up, and then serves the OpenAI API.
- **ui** is a Streamlit app ([`ui/app.py`](ui/app.py)) that speaks only the OpenAI API. Because of
  that, any OpenAI-compatible server (vLLM on a GPU, llama.cpp, Ollama) can replace the engine
  without changing the UI.
- The UI shows **offline** until vLLM's `/health` endpoint answers, then lists the models from
  `/v1/models` and streams replies from `/v1/chat/completions`.

Compared with the original project:

| | Original project | This version |
|---|---|---|
| Hardware | NVIDIA T4 GPU (AWS g4dn) | CPU only: Apple M1 Max (Podman), 2-vCPU arm64 VM (Kubernetes) |
| Engine | vLLM 0.6.3 CUDA, built into a custom image | official `vllm/vllm-openai-cpu:v0.34.0-arm64`, no custom image |
| Model | Qwen2-1.5B-Instruct, float16 | Qwen2.5-0.5B-Instruct, float16 |
| Layout | vLLM + Streamlit in one container | two services, each with its own image, health checks and lifecycle |
| Ways to run | `docker run` | Podman script, Docker Compose, Helm chart |
| Kubernetes | none | Helm chart: probes, model cache, optional API key Secret, `helm test` |

## Repository layout

```
002-self-hosted-llm-chat/
├── ui/
│   ├── app.py                  Streamlit chat UI (OpenAI API client)
│   ├── requirements.txt
│   └── Dockerfile              python:3.13-slim, non-root, health check
├── podman/
│   ├── up.sh                   Option A: start vLLM + UI with Podman (or Docker)
│   └── down.sh
├── compose.yaml                Option B: Docker Compose
├── chart/
│   ├── llm-chat/               Option C: Helm chart
│   └── values-multipass.yaml   overrides for a local multipass/kubeadm cluster
├── scripts/load-image.sh       copy a local image onto cluster nodes (no registry)
└── docs/chat-ui.png
```

## Prerequisites

- **A container engine**: Docker Desktop, Docker Engine, or Podman.
  - Give it **at least 6 GB of memory**. With Podman on macOS: `podman machine set --memory 6144`.
  - Image architecture: the defaults are for **arm64** (Apple Silicon, Graviton). On Intel/AMD,
    use the `v0.34.0-x86_64` tag of the vLLM image (see [Configuration reference](#configuration-reference)).
- **About 5 GB of disk**: the vLLM image is ~4 GB and the model ~1 GB.
- **Internet access on first start**, to pull the image and download the model.
- For Option C: a Kubernetes cluster with a node that has **8 GB of memory or more**, plus `kubectl` and Helm 3+.

No GPU and no Hugging Face account are needed for the default model.

## Option A: Podman script

The quickest way to run it on a laptop.

```bash
cd 002-self-hosted-llm-chat
./podman/up.sh
```

The script creates a `llm-chat` network and an `hf-cache` volume, builds the UI image if it's
missing, and starts both containers. It then waits until the model is loaded:

```
starting vLLM (Qwen/Qwen2.5-0.5B-Instruct) ...
starting UI ...
waiting for vLLM to load the model (first run downloads it) ...
ready after ~65s:  UI http://localhost:8501   API http://localhost:8000/v1
```

Open **http://localhost:8501** and chat. To stop:

```bash
./podman/down.sh              # the hf-cache volume is kept, so the next start skips the download
podman volume rm hf-cache     # optional: delete the downloaded models
```

Settings are environment variables, e.g. `MODEL=Qwen/Qwen2.5-1.5B-Instruct ./podman/up.sh`. To
use Docker instead of Podman, set `ENGINE=docker`.

## Option B: Docker Compose

[`compose.yaml`](compose.yaml) defines the same two services:

- `vllm` has a health check on `/health`, with up to 15 minutes for the model to download and warm up.
- `ui` starts only once that health check passes (`depends_on: condition: service_healthy`), runs
  with a read-only filesystem, and restarts automatically.
- Models are stored in the named volume `hf-cache`, so they are downloaded once.

### 1. Install Compose

- **Docker Desktop** already includes Compose: check with `docker compose version`.
- **Docker Engine on Linux**: install the `docker-compose-plugin` package.
- **Podman**: `podman compose` needs a compose provider. Install one, e.g.
  `brew install docker-compose` (macOS) or `pip install podman-compose`.

### 2. Start the stack

```bash
cd 002-self-hosted-llm-chat
docker compose up -d --build        # with Podman: podman compose up -d --build
```

`--build` builds the UI image from [`ui/`](ui). The first start pulls the ~4 GB vLLM image and
downloads the model, so it takes a few minutes.

### 3. Watch the model load

```bash
docker compose ps                   # vllm shows "health: starting", then "healthy"
docker compose logs -f vllm         # wait for: "Application startup complete."
```

The `ui` container starts only once `vllm` is healthy, so `docker compose ps` lists it only after
the model has loaded.

### 4. Use it

- Chat UI: **http://localhost:8501**
- API: **http://localhost:8000/v1** (see [Using the API directly](#using-the-api-directly))

```bash
curl -s localhost:8000/v1/models    # quick check: lists Qwen/Qwen2.5-0.5B-Instruct
```

### 5. Change settings

Compose reads the same variables as the Podman script, from the shell or from a `.env` file next
to `compose.yaml`:

```bash
# .env
MODEL=Qwen/Qwen2.5-1.5B-Instruct
MAX_MODEL_LEN=2048
KV_CACHE_GIB=2
# Intel/AMD hosts:
# VLLM_IMAGE=docker.io/vllm/vllm-openai-cpu:v0.34.0-x86_64
```

```bash
docker compose up -d                # recreates the containers whose settings changed
docker compose config               # prints the final configuration after variable substitution
```

### 6. Stop and clean up

```bash
docker compose down                 # stop and remove the containers and network; keep the models
docker compose down -v              # also delete the hf-cache volume (models are downloaded again)
```

## Option C: Kubernetes with Helm

The chart is in [`chart/llm-chat`](chart/llm-chat). It deploys:

| Resource | Purpose |
|---|---|
| Deployment + Service `llm-chat-vllm` (ClusterIP :8000) | vLLM, reachable only inside the cluster |
| Deployment + Service `llm-chat-ui` (NodePort 30851) | the chat UI |
| PersistentVolumeClaim (optional) | model cache, kept when the release is uninstalled |
| Secret (optional) | API key shared by vLLM and the UI |
| Test Pod (`helm test`) | sends one real chat request through the vLLM Service |

### 1. Make the UI image available to the cluster

The vLLM image is public, so nodes pull it from Docker Hub. The UI image is built locally, so
either push it to a registry your cluster can pull from:

```bash
docker build -t <registry>/llm-chat-ui:0.1.0 ui && docker push <registry>/llm-chat-ui:0.1.0
# then install with: --set ui.image.repository=<registry>/llm-chat-ui
```

or, on a local cluster without a registry (multipass VMs running CRI-O, as in this repo), copy it
straight onto the node:

```bash
podman build -t localhost/llm-chat-ui:0.1.0 ui
scripts/load-image.sh localhost/llm-chat-ui:0.1.0 k8s-worker1
```

### 2. Install the chart

Make sure `kubectl` points at the right cluster first:

```bash
export KUBECONFIG=~/.kube/multipass-kubeadm.yaml    # your cluster's kubeconfig
kubectl config current-context
```

```bash
helm upgrade --install llm-chat chart/llm-chat \
  --namespace llm-chat --create-namespace \
  -f chart/values-multipass.yaml                    # omit or replace for other clusters
```

[`chart/values-multipass.yaml`](chart/values-multipass.yaml) pins both pods to the 8 GB worker
and caches models on that node's disk (`hostPath`), because the cluster has no StorageClass. On a
cluster with a StorageClass, use `--set vllm.modelCache.type=pvc` instead.

### 3. Wait for the model and run the test

```bash
kubectl -n llm-chat rollout status deploy/llm-chat-vllm --timeout=15m
kubectl -n llm-chat get pods
helm test llm-chat -n llm-chat
kubectl -n llm-chat logs llm-chat-test-chat         # "model replied: PONG!"
```

### 4. Open the UI

Either use the NodePort directly, at `http://<node-ip>:30851`, or port-forward to localhost:

```bash
kubectl -n llm-chat port-forward svc/llm-chat-ui 8502:80
open http://localhost:8502
```

On macOS, a browser needs **Local Network** permission to open a VM's IP such as
`192.168.x.x` (see [Troubleshooting](#troubleshooting)). Port-forwarding to `localhost` avoids that.

### 5. Upgrade or remove

```bash
helm upgrade llm-chat chart/llm-chat -n llm-chat -f chart/values-multipass.yaml \
  --set vllm.maxModelLen=2048                       # any value change
helm uninstall llm-chat -n llm-chat
kubectl delete namespace llm-chat
```

### What the chart does and why

- **`strategy: Recreate` for vLLM.** A rolling update would run two model replicas at once and need twice the memory.
- **A startupProbe with a 15-minute budget.** It covers model download and warm-up on `/health`; after that, readiness and liveness probes take over, so a slow first start is never killed.
- **A selectable model cache**: `emptyDir`, `hostPath` or `pvc` (`vllm.modelCache.type`). The PVC has `helm.sh/resource-policy: keep`, so models survive `helm uninstall`.
- **A memory-backed `/dev/shm`** `emptyDir`, which vLLM's worker processes need.
- **Memory requests and limits, but no CPU limit**: CPU throttling directly increases token latency.
- **An optional API key**: `vllm.apiKey` (or `vllm.existingApiKeySecret`) is stored in a Secret and used by both vLLM (`VLLM_API_KEY`) and the UI.
- **A hardened UI pod**: non-root UID 10001, read-only root filesystem, all capabilities dropped, no service-account token.
- **One known gap**: the official vLLM image runs as root. Hardening it means building a custom image.

## Using the API directly

vLLM speaks the OpenAI API, so curl or any OpenAI SDK works. With Option A or B the API is on
`localhost:8000`; on Kubernetes, port-forward first with
`kubectl -n llm-chat port-forward svc/llm-chat-vllm 8000:8000`.

```bash
curl -s localhost:8000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
        "model": "Qwen/Qwen2.5-0.5B-Instruct",
        "messages": [{"role": "user", "content": "What is a Kubernetes Deployment?"}],
        "max_tokens": 100
      }' | python3 -m json.tool
```

```python
from openai import OpenAI   # pip install openai

client = OpenAI(base_url="http://localhost:8000/v1", api_key="unused")
reply = client.chat.completions.create(
    model="Qwen/Qwen2.5-0.5B-Instruct",
    messages=[{"role": "user", "content": "Explain Helm in one sentence."}],
)
print(reply.choices[0].message.content)
```

If you set an API key, send it as `Authorization: Bearer <key>` (or `api_key=` in the SDK).

## Configuration reference

| Setting | Podman script / Compose | Helm value | Default |
|---|---|---|---|
| Model (any Hugging Face chat/instruct model) | `MODEL` | `vllm.model` | `Qwen/Qwen2.5-0.5B-Instruct` |
| Weight precision | `DTYPE` | `vllm.dtype` | `float16` |
| Max context length (tokens) | `MAX_MODEL_LEN` | `vllm.maxModelLen` | `4096` |
| KV cache memory (GiB) | `KV_CACHE_GIB` | `vllm.kvCacheGiB` | `1` |
| vLLM image | `VLLM_IMAGE` | `vllm.image.repository` / `.tag` | `docker.io/vllm/vllm-openai-cpu:v0.34.0-arm64` |
| Hugging Face token (gated models) | `HF_TOKEN` | `vllm.hfTokenSecret` | none |
| API key | none | `vllm.apiKey` / `vllm.existingApiKeySecret` | none |
| Extra vLLM flags | none | `vllm.extraArgs` | `[]` |
| Model cache | volume `hf-cache` | `vllm.modelCache.type` | `emptyDir` |
| UI system prompt | `SYSTEM_PROMPT` | `ui.systemPrompt` | "You are a helpful, concise assistant." |
| UI exposure | port 8501 | `ui.service.type` / `.nodePort` | `NodePort` / `30851` |

**Choosing `DTYPE`:** use `bfloat16` only on CPUs with BF16 instructions (Graviton 3+, Apple M2+,
recent Xeon). On Apple M1 and other CPUs without BF16, keep `float16` (see
[Lessons learned](#lessons-learned)).

**Bigger models** need more memory, roughly 2 bytes per parameter in float16 plus the KV cache:
a 1.5B model needs about 3 GB of weights. On GPUs, use the `vllm/vllm-openai` image and
request `nvidia.com/gpu` in `vllm.resources`.

## Results

Measured with Qwen2.5-0.5B-Instruct, float16, on CPU:

| | Podman (M1 Max VM, 6 vCPU, 6 GiB) | Kubernetes (worker VM, 2 vCPU, 8 GiB) |
|---|---|---|
| Cold start (download + load + warm-up) | ~65 s | ~110 s |
| Time to first token | 0.17 s | 0.4 s |
| Generation speed | ~30 tokens/s | 10-13.5 tokens/s |
| vLLM memory | ~5 GB | ~5.5 GB |

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| UI says **offline** | vLLM is still loading the model (1-2 minutes; the first start also downloads it). Wait, then click **Refresh**. Check with `docker compose logs -f vllm` or `kubectl -n llm-chat logs -f deploy/llm-chat-vllm`. |
| vLLM stuck on "Warming up" for many minutes, logs show `Failed to create oneDNN linear` | The CPU has no BF16 support and the model defaults to bfloat16. Use `DTYPE=float16`. |
| vLLM worker dies, `dmesg` shows `Out of memory: Killed process (VLLM::Worker)` | Not enough memory. Give the VM/node more memory, lower `KV_CACHE_GIB` or `MAX_MODEL_LEN`, use a smaller model, or avoid `float32`. |
| `exec format error` | Wrong image architecture: use the `-x86_64` vLLM tag on Intel/AMD and the `-arm64` tag on ARM. |
| Browser: "site can't be reached" for `http://192.168.x.x:30851`, but `curl` works | macOS blocks local network access per app. Enable your browser in **System Settings → Privacy & Security → Local Network**, then restart it. Or use `kubectl port-forward` to localhost. |
| `kubectl`/`helm` cannot connect, or talks to the wrong cluster | A new shell uses your default kubeconfig. `export KUBECONFIG=...` for the intended cluster and confirm with `kubectl config current-context` before running `helm`. |
| Pod stuck in `ErrImageNeverPull` / `ImagePullBackOff` for the UI | The UI image isn't on that node. Push it to a registry, or run `scripts/load-image.sh` for the node the pod is scheduled on. |
| `podman compose`: "looking up compose provider failed" | Install a provider: `brew install docker-compose` or `pip install podman-compose`. |

## Lessons learned

- **The dtype must match the hardware.** Qwen2.5 defaults to bfloat16, but the M1 has no BF16
  instructions. vLLM logged `Failed to create oneDNN linear ... fallback` and was still warming
  up after 9 minutes. float32 avoided that path but doubled the weights (3.1 GiB) and was
  **OOM-killed** in the 6 GiB VM (`dmesg`: `Killed process (VLLM::Worker) anon-rss:4156704kB`).
  float16 is native on the M1: 1.7 GiB of weights and ready in about a minute. The original
  project uses `--dtype float16` for the same reason: the T4 GPU has no BF16 either.
- **Memory is the real budget.** It's weights + KV cache (`VLLM_CPU_KVCACHE_SPACE`) + compile
  warm-up + `/dev/shm`. The 3.7 GiB cluster nodes were too small, so the worker was resized to 8 GiB.
- **CPU inference scales with cores.** Going from 6 to 2 vCPUs cut throughput by more than half.
  On CPU, a small model and a short context matter more than anything else.
- **The OpenAI-compatible API decouples the UI from the engine.** The UI only calls `/health`,
  `/v1/models` and `/v1/chat/completions`, so llama.cpp, Ollama or GPU vLLM can replace the
  engine without touching it.
- **Startup takes minutes, so probes must allow for it.** A plain liveness probe would kill vLLM
  while it is still loading. A startupProbe (Kubernetes) or `start_period` (Compose) gives it time,
  and the UI waits for `/health` instead of failing.
- **A 0.5B model is a demo, not an assistant.** It answers fast but follows instructions loosely
  (asked for 3 bullets, it wrote a paragraph). On a GPU, or with more cores, try
  `Qwen/Qwen2.5-1.5B-Instruct`.
