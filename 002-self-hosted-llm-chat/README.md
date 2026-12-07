# 002: Self-hosted LLM chat with vLLM: Podman, then Kubernetes with Helm

A private ChatGPT-style app on your own hardware: **vLLM** serves an open-weight model behind an
OpenAI-compatible API, and a small **Streamlit** UI chats with it. No API keys, no per-token billing.

Inspired by [this tech5ense project](https://www.tech5ense.com/p/devops-llm-ai-resume-project-for-beginners-ft-docker-kubernetes-vllm)
([original repo](https://github.com/vishakhasadhwani/llm-deployment-demo)), which runs vLLM on an
AWS GPU instance with Docker. This version is adapted to run **without a GPU**, and adds the
Kubernetes and Helm part the original only mentions in its title.

```
            Phase 1: Podman                              Phase 2: Kubernetes (Helm)
 browser ─► :8501 llm-ui ──► llm-vllm:8000        browser ─► NodePort 30851 ─► Service ui ─► Pod ui
                 (podman network llm-chat)                                         │
                                  │                               Service vllm (ClusterIP) ─► Pod vllm
                       volume hf-cache (models)                           hostPath / PVC model cache
```

| | Original project | This version |
|---|---|---|
| Hardware | NVIDIA T4 GPU (AWS g4dn) | CPU only: Apple M1 Max (Podman), 2-vCPU arm64 VM (Kubernetes) |
| Engine | vLLM 0.6.3 CUDA, built into a custom image | official `vllm/vllm-openai-cpu:v0.34.0-arm64`, no custom image |
| Model | Qwen2-1.5B-Instruct, float16 | Qwen2.5-0.5B-Instruct, float16 |
| Layout | vLLM + Streamlit in one container | two services, each with its own image, probes and scaling |
| Kubernetes | none | Helm chart: probes, model cache, optional API key Secret, `helm test` |

## Phase 1: Podman

```bash
podman build -t localhost/llm-chat-ui:0.1.0 ui     # the up script builds it too if missing
./podman/up.sh                                     # vLLM + UI, waits until the model is loaded
open http://localhost:8501                         # chat UI
curl localhost:8000/v1/models                      # OpenAI-compatible API
./podman/down.sh                                   # stop (the model cache volume is kept)
```

Settings via environment: `MODEL`, `DTYPE`, `MAX_MODEL_LEN`, `KV_CACHE_GIB`, `VLLM_IMAGE`
(use the `-x86_64` tag on Intel/AMD), `ENGINE=docker`.

### Or with Docker Compose

[`compose.yaml`](compose.yaml) runs the same two services. The UI starts only once vLLM's health
check passes, and models are kept in a named volume.

```bash
docker compose up -d --build                  # or: podman compose up -d --build
docker compose logs -f vllm                   # watch the model load
docker compose down                           # add -v to also delete the downloaded models
MODEL=Qwen/Qwen2.5-1.5B-Instruct docker compose up -d   # same variables as podman/up.sh
```

## Phase 2: Kubernetes with Helm

The chart is in [`chart/llm-chat`](chart/llm-chat).
[`chart/values-multipass.yaml`](chart/values-multipass.yaml) adapts it to a local multipass kubeadm
cluster (no registry, no StorageClass).

```bash
export KUBECONFIG=~/.kube/multipass-kubeadm.yaml

# The cluster has no registry: copy the UI image into the worker's CRI-O store.
# (vLLM's image is public; the node pulls it from Docker Hub.)
scripts/load-image.sh localhost/llm-chat-ui:0.1.0 k8s-worker1

helm upgrade --install llm-chat chart/llm-chat -n llm-chat --create-namespace \
  -f chart/values-multipass.yaml
kubectl -n llm-chat rollout status deploy/llm-chat-vllm --timeout=15m
helm test llm-chat -n llm-chat          # sends a real chat request through the vLLM Service
open http://<worker-ip>:30851           # chat UI via NodePort

helm uninstall llm-chat -n llm-chat
```

What the chart does:

- **vLLM Deployment** with `strategy: Recreate`. A rolling update would run two model replicas at once and need twice the memory.
- **startupProbe** on `/health` with a 15-minute budget for model download and warm-up. After that, readiness and liveness probes take over, so a slow first start is never killed.
- **Model cache**: `emptyDir`, `hostPath` or `pvc` (`vllm.modelCache.type`). The PVC is kept on uninstall, so models aren't downloaded again.
- **`/dev/shm`** is a memory-backed `emptyDir`, which vLLM's worker processes need.
- **Memory requests and limits, but no CPU limit**: CPU throttling directly increases token latency.
- **Optional API key**: `vllm.apiKey` (or `existingApiKeySecret`) puts the key in a Secret, used by both vLLM (`VLLM_API_KEY`) and the UI.
- **Hardened UI**: non-root UID 10001, read-only root filesystem, all capabilities dropped, no service-account token.
- **vLLM image**: the official vLLM image still runs as root. Hardening it means a custom image.

Useful values: `vllm.model`, `vllm.dtype`, `vllm.maxModelLen`, `vllm.kvCacheGiB`, `vllm.extraArgs`,
`vllm.image.tag`, `vllm.resources`, `ui.service.type` (`ClusterIP` plus port-forward, or put an Ingress in front).

## Results

| | Podman (M1 Max VM, 6 vCPU, 6 GiB) | Kubernetes (worker VM, 2 vCPU, 8 GiB) |
|---|---|---|
| Cold start (download + load + warm-up) | ~65 s | ~110 s |
| Generation speed | ~30 tokens/s | ~13.5 tokens/s |
| First token | 0.17 s | |

## Lessons learned

- **The dtype must match the hardware.** Qwen2.5 defaults to bfloat16, but the M1 has no BF16
  instructions. vLLM logged `Failed to create oneDNN linear ... fallback` and was still warming
  up after 9 minutes. float32 avoided that path but doubled the weights (3.1 GiB) and was
  **OOM-killed** in the 6 GiB VM (`dmesg`: `Killed process (VLLM::Worker) anon-rss:4156704kB`).
  float16 is native on the M1: 1.7 GiB of weights and ready in about a minute. The original project
  uses `--dtype float16` for the same reason: the T4 GPU has no BF16 either.
- **Memory is the real budget.** Weights + KV cache (`VLLM_CPU_KVCACHE_SPACE`) + compile warm-up
  + `/dev/shm`. The 3.7 GiB cluster nodes were too small, so the worker was resized to 8 GiB.
- **CPU inference scales with cores.** Going from 6 to 2 vCPUs cut throughput by more than half.
  On CPU, a small model and a short context matter more than anything else.
- **The OpenAI-compatible API decouples the UI from the engine.** The UI only calls `/health`,
  `/v1/models` and `/v1/chat/completions`, so llama.cpp, Ollama or GPU vLLM can replace the engine
  without touching it.
- **A 0.5B model is a demo, not an assistant.** It answers fast but follows instructions loosely
  (asked for 3 bullets, wrote a paragraph). On a GPU, or with more cores, use
  `--set vllm.model=Qwen/Qwen2.5-1.5B-Instruct`.
