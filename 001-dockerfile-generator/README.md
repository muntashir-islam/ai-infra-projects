# dockergen: Dockerfile generation with a local LLM

Reads a project (manifests such as `requirements.txt`/`package.json`, the file tree and
entry-point sources), asks a local open-weight model through Ollama for a Dockerfile, then
**does not trust it**. Each attempt goes through three checks:

1. **lint**: pinned base tag, non-root `USER`, a `CMD`, `COPY` sources that exist, apt/pip cache hygiene
2. **build**: `docker build` / `podman build`
3. **smoke run** (`--smoke`): the container must stay up or exit 0

Any failure goes back to the model: the failing step and its error lines (cache noise
removed), plus a diagnosis for well-known failures. If the model returns a Dockerfile that
already failed, the conversation restarts with a list of what failed and a higher temperature.

## Run it locally

```bash
ollama pull qwen2.5-coder:7b          # ~4.7 GB at Q4; fits easily in 32 GB unified memory
podman machine start                  # or Docker; the tool uses whichever is on PATH
python3 dockergen.py examples/flask-api --smoke
python3 dockergen.py path/to/project -o Dockerfile.ai --smoke
python3 dockergen.py path/to/project --print-context   # see exactly what the model is sent
```

Standard library only (Python 3.9+). Options: `--model`, `--host`, `--no-build`, `--engine`, `--force`, `-n` (attempts, default 6).

## Add a new project: no Dockerfile needed

Add any project under `examples/` (or point the tool at a project anywhere on disk) and the
local model writes the Dockerfile for it. There are no per-language templates: the tool sends the
project's manifest and entry point to Ollama, and the model works out the base image, build
steps and start command. For example, the Go project in [`examples/go-api`](examples/go-api) is
just two files:

```
examples/go-api/
├── go.mod      ← module name and Go version
└── main.go     ← HTTP server on :8080
```

```bash
python3 dockergen.py examples/go-api --smoke
```

For best results, give the project:

- **A manifest** the tool recognizes: `go.mod`, `requirements.txt`, `pyproject.toml`,
  `package.json`, `Cargo.toml`, `pom.xml`, `build.gradle`, `Gemfile`, `composer.json` and others.
  A lockfile (`go.sum`, `package-lock.json`, ...) is noticed too, so the model can use it.
- **A clearly named entry file**, e.g. `main.go`, `app.py`, `server.js` or `index.ts`. The
  model reads it to find the port and the start command.
- **A pinned runtime version** where the ecosystem has one, e.g. the `go` line in `go.mod`,
  `.python-version` or `engines` in `package.json`.

Use `--print-context` to check what the model will see before generating. Always review the
result: the model can get a build working that still isn't a good image.

## Results on the examples (qwen2.5-coder:7b, M1 Max)

| project | attempts | notes |
|---|---|---|
| `flask-api` | 1 | `python:3.12-slim`, gunicorn, non-root, 164 MB. An earlier run passed but installed `build-essential` for nothing (489 MB): a passing build does not mean a good Dockerfile. |
| `node-api` | 1 | `node:22-slim`, `npm ci`, non-root, 258 MB. |
| `ts-api` | 2 | Attempt 1 was rejected by lint before building (`tsconfig.json` not copied; `--only=production` in the build stage). |
| `go-api` | - | Not run yet. The lint has no Go-specific checks, so Go mistakes (old `golang` tag, missing `CGO_ENABLED=0` for a `scratch` image) are only caught by the build and smoke test. |

What made the 7B model reliable, in order of impact:

- **Lint before build.** Catches the model's usual mistakes in milliseconds and names the fix: a
  build stage missing `tsconfig.json`, prod-only installs before `tsc`, no `node_modules` in the final
  stage, relative `COPY --from` paths, `RUN npm start` (hangs the build), end-of-life `node`/`python`, root user.
- **Diagnoses, not raw logs.** The failing step and error lines, plus an explanation for known failures.
- **Every earlier problem in each feedback message.** Without it the model fixed one bug and
  re-introduced the previous one.
- **Smoke test.** Some Dockerfiles build fine and crash on start (`Cannot find module 'fastify'`).

Still review the result: the ts-api file is single-stage, so `typescript` ships in the image.

## Model size and quantization

A 7B model at Q4_K_M is ~4.7 GB of weights (about 4.5 bits per parameter) plus KV cache for
the 16k context, and answers in 2-10 s here. 14B Q4 (~9 GB) gives better first attempts and
still fits in 32 GB; 32B Q4 (~20 GB) fits but is slow and leaves less memory for the Podman VM and builds.
Q8 roughly doubles memory for a small quality gain. Try `-m qwen2.5-coder:14b`.
