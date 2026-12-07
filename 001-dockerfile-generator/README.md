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
python3 dockergen.py path/to/project -o Dockerfile.ai --smoke -n 6
python3 dockergen.py path/to/project --print-context   # see exactly what the model is sent
```

Standard library only (Python 3.9+). Options: `--model`, `--host`, `--no-build`, `--engine`, `--force`.

## Results on the examples (qwen2.5-coder:7b, M1 Max)

| project | attempts | notes |
|---|---|---|
| `flask-api` | 1 | `python:3.12-slim`, gunicorn, non-root, 164 MB. An earlier run passed but installed `build-essential` for nothing (489 MB): a passing build does not mean a good Dockerfile. |
| `node-api` | 1 | `node:22-slim`, `npm ci`, non-root, 258 MB. |
| `ts-api` | 2 | Attempt 1 was rejected by lint before building (`tsconfig.json` not copied; `--only=production` in the build stage). |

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
