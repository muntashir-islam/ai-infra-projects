# AI Infra Projects

Hands-on projects at the intersection of AI and infrastructure: LLM-powered DevOps tools,
local open-weight models, Kubernetes, and the infrastructure for serving AI.

Each project lives in its own numbered folder with its own README. Some are small
experiments; the ones that grow up may move to a repository of their own.

| # | Project | What it does | Stack |
|---|---------|--------------|-------|
| 001 | [Dockerfile generator](001-dockerfile-generator/) | Generates a Dockerfile for any project (Python, Node, TypeScript, Go, ...) with a local LLM, then lints, builds and smoke-tests it, feeding every failure back to the model until it works. | Python, Ollama, Podman/Docker |

## Running the projects

Most projects run fully locally. Common prerequisites:

- [Ollama](https://ollama.com) for local models (e.g. `ollama pull qwen2.5-coder:7b`)
- Docker or Podman
- Python 3.9+
