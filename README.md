# AI Infra Projects

Hands-on projects at the intersection of AI and infrastructure: LLM-powered DevOps tools,
local open-weight models, Kubernetes, and the infrastructure for serving AI.

Each project lives in its own numbered folder with its own README. Some are small
experiments; the ones that grow up may move to a repository of their own.

| # | Project | What it does | Stack |
|---|---------|--------------|-------|
| 001 | [Dockerfile generator](001-dockerfile-generator/) | Generates a Dockerfile for any project (Python, Node, TypeScript, Go, ...) with a local LLM, then lints, builds and smoke-tests it, feeding every failure back to the model until it works. | Python, Ollama, Podman/Docker |
| 002 | [Self-hosted LLM chat](002-self-hosted-llm-chat/) | vLLM (CPU) behind an OpenAI-compatible API with a Streamlit chat UI: run with Podman, then deploy to Kubernetes with a Helm chart. | vLLM, Streamlit, Podman, Kubernetes, Helm |
| 003 | [SGLang chat + benchmark](003-sglang-chat/) | The same chat app served by SGLang instead of vLLM (engines are swappable thanks to the OpenAI-compatible API), with a restyled chat UI, on Podman, Compose and Helm, plus a benchmark tool comparing the two engines. GPU-ready overrides included. | SGLang, vLLM, Podman, Kubernetes, Helm |
| 004 | [Kubernetes self-healing agent](004-k8s-healing-agent/) | An agent watches one namespace; when a pod fails it sends the events, logs and spec to a local LLM running in the cluster, which chooses one fix from an allow-list. The agent validates and dry-runs the fix, applies it, verifies the rollout, and escalates what it can't fix safely (e.g. a missing Secret). | Ollama, Python, Kubernetes, Helm, RBAC |

## Running the projects

Most projects run fully locally. Common prerequisites:

- [Ollama](https://ollama.com) for local models (e.g. `ollama pull qwen2.5-coder:7b`)
- Docker or Podman
- Python 3.9+
- For Kubernetes projects: a cluster (a local kubeadm/multipass, kind or minikube cluster works), kubectl and Helm
