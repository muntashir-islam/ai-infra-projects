#!/usr/bin/env python3
"""dockergen: generate a Dockerfile for a project with a local LLM (Ollama),
then validate it (static lint -> real build -> optional smoke run) and feed
any failure back to the model until it works or we run out of attempts.

Standard library only, Python 3.9+.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Callable, Dict, List, Optional, Tuple

DEFAULT_MODEL = os.environ.get("DOCKERGEN_MODEL", "qwen2.5-coder:7b")
DEFAULT_OLLAMA = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434")

# Files that describe how a project is built/run. Sent to the model in full.
MANIFESTS = {
    "requirements.txt", "pyproject.toml", "setup.py", "setup.cfg", "Pipfile",
    "poetry.lock", "uv.lock", "package.json", "tsconfig.json", "go.mod",
    "Cargo.toml", "pom.xml", "build.gradle", "build.gradle.kts", "Gemfile",
    "composer.json", "mix.exs", "Procfile", ".nvmrc", ".python-version",
    "runtime.txt", "Makefile",
}
# Lockfiles: only their presence matters (they decide `npm ci` vs `npm install`, etc.).
LOCKFILES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "go.sum", "Cargo.lock", "Gemfile.lock"}
SOURCE_EXT = {".py", ".js", ".mjs", ".cjs", ".ts", ".go", ".rs", ".java", ".rb", ".php"}
ENTRY_HINTS = ("main", "app", "server", "index", "manage", "wsgi", "asgi", "cmd")
SKIP_DIRS = {".git", "node_modules", "venv", ".venv", "__pycache__", "dist", "build",
             "target", ".idea", ".vscode", ".mypy_cache", ".pytest_cache", "vendor"}
MAX_FILE_CHARS = 4000
MAX_CONTEXT_CHARS = 24000

SYSTEM_PROMPT = """You are a senior DevOps engineer who writes production-grade Dockerfiles.
Given a project's file tree and key files, write ONE Dockerfile for it.

Rules:
- Use an official, slim base image with a pinned version tag (never `latest`), matching the
  language version the project asks for. Use supported runtimes: Node 22 or 24 (e.g. `node:22-slim`),
  Python 3.12 or 3.13 (e.g. `python:3.12-slim`). Older Node and Python versions are end-of-life.
- Copy dependency manifests first and install dependencies before copying the rest of the
  source, so layers cache well. Use the lockfile when present (e.g. `npm ci`).
- Use a multi-stage build when there is a compile/build step (TypeScript, Go, Rust, Java,
  frontend bundles); the final stage holds only runtime artifacts.
- Do not install dev dependencies or build tools in the final image. Clean package caches
  (`pip install --no-cache-dir`, `rm -rf /var/lib/apt/lists/*`, `npm cache clean`).
- Run as a non-root user (create one if the base image has none) via `USER`.
- `EXPOSE` the port the app actually listens on, read it from the source.
- Use exec-form `CMD ["..."]` and a production server where the stack has one
  (e.g. gunicorn for Flask/Django, `node server.js` not `npm start` with nodemon).
- Only COPY files that exist in the file tree. Never bake secrets into the image.
Reply with the Dockerfile only, inside a single ```dockerfile code block, no explanation."""


# ---------------------------------------------------------------- context ---

def read_project(root: str) -> Dict[str, Optional[str]]:
    """Walk a project and return {relative_path: content or None}.
    Content is kept only for files worth showing the model."""
    files: Dict[str, Optional[str]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
        for name in sorted(filenames):
            rel = os.path.relpath(os.path.join(dirpath, name), root)
            if len(files) >= 400:
                return files
            files[rel] = None
            if _is_interesting(rel):
                try:
                    with open(os.path.join(root, rel), encoding="utf-8", errors="replace") as fh:
                        files[rel] = fh.read(MAX_FILE_CHARS + 1)
                except OSError:
                    pass
    return files


def _is_interesting(rel: str) -> bool:
    base = os.path.basename(rel)
    if base in MANIFESTS or base == "Dockerfile.hint":
        return True
    stem, ext = os.path.splitext(base)
    depth = rel.count(os.sep)
    return ext in SOURCE_EXT and depth <= 2 and any(h in stem.lower() for h in ENTRY_HINTS)


def build_context(files: Dict[str, Optional[str]]) -> str:
    """Turn the file map into the prompt the model sees."""
    tree = "\n".join(sorted(files))
    present_locks = sorted(p for p in files if os.path.basename(p) in LOCKFILES)
    parts = ["## File tree\n" + tree]
    if present_locks:
        parts.append("## Lockfiles present\n" + "\n".join(present_locks))
    budget = MAX_CONTEXT_CHARS - len(parts[0])
    # Manifests first, then entry-point sources.
    ordered = sorted((p for p, c in files.items() if c is not None),
                     key=lambda p: (os.path.basename(p) not in MANIFESTS, p.count(os.sep), p))
    for path in ordered:
        content = files[path] or ""
        if len(content) > MAX_FILE_CHARS:
            content = content[:MAX_FILE_CHARS] + "\n... (truncated)"
        block = "## {}\n```\n{}\n```".format(path, content)
        if len(block) > budget:
            continue
        parts.append(block)
        budget -= len(block)
    return "\n\n".join(parts)


# -------------------------------------------------------------------- llm ---

def ollama_chat(messages: List[dict], model: str, host: str, timeout: int = 600,
                temperature: float = 0.2) -> str:
    body = json.dumps({
        "model": model,
        "messages": messages,
        "stream": False,
        "options": {"temperature": temperature, "num_ctx": 16384},
    }).encode()
    req = urllib.request.Request(host.rstrip("/") + "/api/chat", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)["message"]["content"]
    except urllib.error.HTTPError as e:
        raise RuntimeError("Ollama returned {}: {}".format(e.code, e.read().decode(errors="replace")))
    except urllib.error.URLError as e:
        raise RuntimeError("Cannot reach Ollama at {} ({}). Is `ollama serve` running?".format(host, e.reason))


def extract_dockerfile(reply: str) -> str:
    m = re.search(r"```(?:dockerfile|Dockerfile|docker)?[ \t]*\n(.*?)```", reply, re.S)
    text = m.group(1) if m else reply
    # Drop any chatter before the first instruction.
    lines = text.strip().splitlines()
    for i, line in enumerate(lines):
        if re.match(r"\s*(#\s*syntax|FROM|ARG)\b", line, re.I):
            lines = lines[i:]
            break
    return "\n".join(lines).strip() + "\n"


# ------------------------------------------------------------------- lint ---

def lint(dockerfile: str, files: Dict[str, Optional[str]]) -> Tuple[List[str], List[str]]:
    """Static checks. Returns (errors, warnings). Errors are sent back to the model."""
    errors: List[str] = []
    warnings: List[str] = []
    # Join line continuations so each instruction is one logical line.
    logical = re.sub(r"\\\s*\n", " ", dockerfile)
    instrs = []
    for line in logical.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            parts = line.split(None, 1)
            instrs.append((parts[0].upper(), parts[1] if len(parts) > 1 else ""))
    keys = [k for k, _ in instrs]
    stage_names = {m.group(1).lower() for _, a in instrs if (m := re.search(r"\bAS\s+(\S+)", a, re.I))}

    if not keys or keys[0] not in ("FROM", "ARG"):
        errors.append("The Dockerfile must start with FROM (or ARG before FROM).")
    for k, a in instrs:
        if k == "FROM":
            image = a.split()[0] if a.split() else ""
            if image.lower() in stage_names or image == "scratch" or "$" in image:
                continue
            ref = image.split("/")[-1]
            if ":" not in ref and "@" not in image:
                errors.append("Base image `{}` has no tag; pin a version.".format(image))
            elif ref.endswith(":latest"):
                errors.append("Base image `{}` uses :latest; pin a version.".format(image))
    if "CMD" not in keys and "ENTRYPOINT" not in keys:
        errors.append("No CMD or ENTRYPOINT: the container would not know what to run.")
    for k, a in instrs:
        if k in ("CMD", "ENTRYPOINT") and not a.lstrip().startswith("["):
            warnings.append("{} uses shell form; exec form (JSON array) handles signals properly.".format(k))
        if "sudo " in a:
            errors.append("Do not use sudo inside a Dockerfile: `{} {}`".format(k, a[:80]))
        if k == "ADD" and not re.search(r"https?://|\.tar", a):
            warnings.append("Use COPY instead of ADD for local files.")
        if k == "RUN" and "apt-get install" in a:
            if "--no-install-recommends" not in a:
                warnings.append("apt-get install without --no-install-recommends.")
            if "/var/lib/apt/lists" not in a:
                warnings.append("apt lists not removed in the same RUN layer.")
        if k == "RUN" and re.search(r"\bpip3? install\b", a) and "--no-cache-dir" not in a:
            warnings.append("pip install without --no-cache-dir.")
    # A RUN that starts the app never exits, so the build hangs until the timeout.
    cmd_line = " ".join(_json_or_shell(a) for k, a in instrs if k in ("ENTRYPOINT", "CMD"))
    for k, a in instrs:
        if k == "RUN" and _starts_app(a, cmd_line):
            errors.append("`RUN {}` starts the application, so the build would never finish. RUN may only "
                          "install or build; starting the app belongs in CMD.".format(a.strip()[:80]))
    errors.extend(_lint_runtime_versions(instrs, stage_names))
    errors.extend(_lint_build_inputs(instrs, files))
    errors.extend(_lint_stage_copies(instrs))
    errors.extend(_lint_node_runtime_deps(instrs, files))
    users = [a.strip() for k, a in instrs if k == "USER"]
    if not users or users[-1].split(":")[0] in ("root", "0"):
        errors.append("The final image runs as root; add a non-root USER.")

    # COPY sources must exist in the project (not stage copies).
    for k, a in instrs:
        if k != "COPY" or "--from" in a:
            continue
        args = [t for t in a.split() if not t.startswith("--")]
        if args and args[0].startswith("["):
            try:
                args = json.loads(" ".join(args))
            except ValueError:
                continue
        for src in args[:-1]:
            src = src.rstrip("/")
            if src in (".", "./", "") or any(ch in src for ch in "*?$"):
                continue
            src = src.lstrip("./") if src.startswith("./") else src
            if src not in files and not any(p.startswith(src + "/") for p in files):
                errors.append("COPY source `{}` does not exist in the project.".format(src))
    return _dedupe(errors), _dedupe(warnings)


# Matched against the start of each command in a RUN (split on && ; ||), so that
# `pip install gunicorn` is fine but `gunicorn app:app` is not.
SERVER_START = re.compile(r"^(\w+=\S+\s+)*(npm\s+(run\s+)?start|yarn\s+start|pnpm\s+start|nodemon|gunicorn\s|"
                          r"uvicorn\s|flask\s+run|python3?\s+(-m\s+(gunicorn|uvicorn|flask\s+run)|"
                          r"\S*manage\.py\s+runserver)|streamlit\s+run)")


def _starts_app(run_arg: str, cmd_line: str) -> bool:
    for segment in re.split(r"&&|\|\||;", _json_or_shell(run_arg)):
        segment = " ".join(segment.split())
        if SERVER_START.match(segment + " ") or (cmd_line and segment == cmd_line):
            return True
    return False


EOL_IMAGES = [  # (image, regex for the major/minor in the tag, predicate, suggestion)
    ("node", r"^(\d+)", lambda v: int(v[0]) < 22, "node:22-slim"),
    ("python", r"^3\.(\d+)", lambda v: int(v[0]) < 10, "python:3.12-slim"),
]
BUILD_RUN = re.compile(r"\b(npm\s+run\s+build|yarn\s+(run\s+)?build|pnpm\s+(run\s+)?build|npx\s+tsc|tsc\b|"
                       r"vite\s+build|next\s+build|ng\s+build|nest\s+build)")
BUILD_CONFIG = re.compile(r"^(tsconfig(\.[\w-]+)?\.json|(vite|webpack|babel|rollup|next|svelte|postcss|tailwind)"
                          r"\.config\.\w+|\.babelrc|nest-cli\.json|angular\.json|\.swcrc)$")


def _stages(instrs: List[Tuple[str, str]]) -> List[List[Tuple[str, str]]]:
    stages: List[List[Tuple[str, str]]] = []
    for k, a in instrs:
        if k == "FROM" or not stages:
            stages.append([])
        stages[-1].append((k, a))
    return stages


def _copy_sources(stage: List[Tuple[str, str]]) -> List[str]:
    """Local (non --from) COPY/ADD sources in a stage, normalized."""
    out = []
    for k, a in stage:
        if k not in ("COPY", "ADD") or "--from" in a:
            continue
        args = [t for t in a.split() if not t.startswith("--")]
        if args and args[0].startswith("["):
            try:
                args = json.loads(" ".join(args))
            except ValueError:
                continue
        out += [src[2:] if src.startswith("./") else src.rstrip("/") for src in args[:-1]]
    return out


def _lint_runtime_versions(instrs, stage_names) -> List[str]:
    errs = []
    for k, a in instrs:
        if k != "FROM" or not a.split():
            continue
        image = a.split()[0]
        if image.lower() in stage_names or ":" not in image:
            continue
        name, tag = image.rsplit(":", 1)
        name = name.split("/")[-1]
        for img, pattern, too_old, suggestion in EOL_IMAGES:
            m = re.match(pattern, tag)
            if name == img and m and too_old(m.groups()):
                errs.append("Base image `{}` is an end-of-life runtime; use a supported one such as `{}`."
                            .format(image, suggestion))
    return errs


def _lint_build_inputs(instrs, files) -> List[str]:
    """A stage that runs a build must copy the build's config files (tsconfig.json, vite.config.ts, ...)."""
    configs = [p for p in files if "/" not in p and BUILD_CONFIG.match(p)]
    errs = []
    for stage in _stages(instrs):
        if not any(k == "RUN" and BUILD_RUN.search(a) for k, a in stage):
            continue
        copied = _copy_sources(stage)
        if "." in copied or "" in copied:
            continue
        for cfg in configs:
            if cfg not in copied:
                errs.append("The stage that runs the build does not copy `{0}`, which the build needs. "
                            "Add `COPY {0} ./` before the build step.".format(cfg))
    return errs


PROD_ONLY = re.compile(r"--only[= ]prod(uction)?|--omit[= ]dev|--production\b|NODE_ENV=production")


def _lint_stage_copies(instrs) -> List[str]:
    errs = []
    for stage in _stages(instrs):
        # Installing production deps only, then building: the build tools are devDependencies.
        if any(k == "RUN" and BUILD_RUN.search(a) for k, a in stage) and \
                any(k in ("RUN", "ENV") and PROD_ONLY.search(a) for k, a in stage):
            errs.append("The stage that runs the build installs production dependencies only "
                        "(`--only=production`/`--omit=dev`), so build tools such as tsc from devDependencies "
                        "are missing. Run plain `npm ci` in the build stage; use `npm ci --omit=dev` only in "
                        "the final stage.")
    for k, a in instrs:
        # COPY --from=stage resolves paths from that stage's filesystem root, not its WORKDIR.
        if k == "COPY" and "--from" in a:
            srcs = [t for t in a.split() if not t.startswith("--")][:-1]
            for src in srcs:
                if not src.startswith("/") and not src.startswith("$"):
                    errs.append("`COPY {}`: paths in COPY --from are resolved from the other stage's root, "
                                "not its WORKDIR. Use the absolute path, e.g. `/app/{}`."
                                .format(a.strip(), src.lstrip("./")))
    return errs


def _lint_node_runtime_deps(instrs, files) -> List[str]:
    """Multi-stage Node image: the final stage must install or copy production node_modules."""
    stages = _stages(instrs)
    pkg = files.get("package.json")
    if len(stages) < 2 or pkg is None:
        return []
    try:
        if not json.loads(pkg).get("dependencies"):
            return []
    except ValueError:
        pass
    final = stages[-1]
    runs_node = any(k in ("CMD", "ENTRYPOINT") and re.search(r"\bnode\b|\bnpm\b", a) for k, a in final)
    has_deps = any((k == "RUN" and re.search(r"\b(npm\s+(ci|install)|yarn(\s+install)?|pnpm\s+install)\b", a))
                   or (k == "COPY" and "node_modules" in a) for k, a in final)
    if runs_node and not has_deps:
        return ["The final stage has no node_modules, so the app's dependencies are missing at runtime. "
                "In the final stage copy package.json and package-lock.json and run `npm ci --omit=dev`."]
    return []


def _json_or_shell(arg: str) -> str:
    """CMD ["node", "server.js"] -> 'node server.js'; shell form is returned as is."""
    arg = arg.strip()
    if arg.startswith("["):
        try:
            return " ".join(json.loads(arg))
        except ValueError:
            pass
    return arg


def _dedupe(items: List[str]) -> List[str]:
    return list(dict.fromkeys(items))


# --------------------------------------------------------- build & smoke ---

def find_engine(preferred: Optional[str] = None) -> Optional[str]:
    for name in ([preferred] if preferred else ["docker", "podman"]):
        if name and shutil.which(name):
            return name
    return None


def _tail(text: str, n: int = 60) -> str:
    return "\n".join(text.strip().splitlines()[-n:])


def docker_build(engine: str, project: str, dockerfile: str, tag: str, timeout: int) -> Tuple[bool, str]:
    cmd = [engine, "build", "-f", dockerfile, "-t", tag, project]
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "Build timed out after {}s.".format(timeout)
    return p.returncode == 0, _tail(p.stdout)


def smoke_test(engine: str, tag: str, seconds: int = 8) -> Tuple[bool, str]:
    """Start the container and require it to still be running (or to have exited 0)."""
    stale = subprocess.run([engine, "ps", "-aq", "--filter", "name=^dockergen-smoke-"],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True).stdout.split()
    if stale:
        subprocess.run([engine, "rm", "-f"] + stale, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    name = "dockergen-smoke-{}".format(os.getpid())
    run = subprocess.run([engine, "run", "-d", "--name", name, tag],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if run.returncode != 0:
        return False, _tail(run.stdout)
    try:
        time.sleep(seconds)
        state = subprocess.run([engine, "inspect", "-f", "{{.State.Running}} {{.State.ExitCode}}", name],
                               stdout=subprocess.PIPE, text=True).stdout.split()
        logs = subprocess.run([engine, "logs", name], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True).stdout
        ok = bool(state) and (state[0] == "true" or (len(state) > 1 and state[1] == "0"))
        return ok, "container state: {}\nlogs:\n{}".format(" ".join(state), _tail(logs, 40))
    finally:
        subprocess.run([engine, "rm", "-f", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# --------------------------------------------------------------- feedback ---

ERROR_LINE = re.compile(r"error|not found|no such file|cannot|failed|traceback|exception|"
                        r"npm err|exit (code|status)|denied|unable to|missing|modulenotfound", re.I)
NOISE = re.compile(r"^(-->|npm notice|Getting image source|Copying (blob|config)|Writing manifest)")

# Known failure signatures -> a concrete diagnosis. Small models fix far more
# reliably when told *why* something failed instead of only seeing the log.
HINTS = [
    (r"(tsc|vite|webpack|next|nest|ng|babel|rollup|esbuild): not found",
     "A build tool from devDependencies is missing because dependencies were installed with "
     "`--only=production`/`--omit=dev`. Use a multi-stage build: in a `build` stage run `npm ci` "
     "(all deps) and the build; in the final stage run `npm ci --omit=dev` and COPY --from=build "
     "only the compiled output."),
    (r"Cannot find module|MODULE_NOT_FOUND",
     "Node cannot find a module at runtime: check that compiled output (e.g. dist/) and "
     "node_modules are both present in the final stage and the CMD path is correct."),
    (r"ModuleNotFoundError|No module named",
     "A Python module is missing at runtime: make sure requirements are installed in the same "
     "image/stage that runs the app and that the app's source files were copied."),
    (r"useradd: (command )?not found|addgroup: (command )?not found|adduser: (command )?not found",
     "The user-creation command does not exist in this base image. Alpine uses "
     "`addgroup -S app && adduser -S app -G app`; Debian uses `useradd`. Node images already ship a `node` user."),
    (r"(apt-get|apk): (command )?not found",
     "Wrong package manager for this base image: Debian/Ubuntu use apt-get, Alpine uses apk."),
    (r"manifest unknown|not found: manifest|failed to resolve reference|name unknown",
     "The base image tag does not exist. Use a real, commonly published tag such as `node:20-slim` or `python:3.12-slim`."),
    (r"EACCES|Permission denied",
     "A permission error: files were created as root but the app runs as a non-root user. "
     "Use `COPY --chown=<user>:<user>` or chown before `USER`."),
    (r"exec format error|exec: .*: not found|executable file not found",
     "The CMD/ENTRYPOINT points at something that is not an executable in the image. Check the path and the binary name."),
    (r"Build timed out",
     "The build never finished. A RUN step most likely starts the app or another long-running "
     "process (e.g. `RUN npm start`, `RUN python app.py`). RUN may only install or build; "
     "starting the app belongs in CMD."),
    (r"Address already in use|EADDRINUSE", "The port is already used inside the container."),
]


def summarize_failure(output: str, max_lines: int = 30) -> str:
    """Keep the failing build step and error-looking lines; drop cache/pull noise."""
    lines = [l for l in output.splitlines() if l.strip() and not NOISE.match(l.strip())]
    last_step = ""
    for l in lines:
        if l.startswith("STEP ") or l.startswith("#") and "[" in l:
            last_step = l
    errs = [l for l in lines if ERROR_LINE.search(l)]
    picked = ([last_step] if last_step else []) + errs[-max_lines:]
    return "\n".join(_dedupe(picked)) or _tail(output, max_lines)


MISSING_FILE = re.compile(r"(?:path does not exist|no such file or directory|can't open file|cannot find|"
                          r"ENOENT[^']*)[:,]?\s*(?:open\s+)?['\"]?([\w./@-]+)", re.I)


def diagnose(output: str, files: Optional[Dict[str, Optional[str]]] = None) -> List[str]:
    hints = [hint for pattern, hint in HINTS if re.search(pattern, output, re.I)]
    # A file the build could not find but that exists in the project: it was not copied.
    for m in MISSING_FILE.finditer(output):
        name = m.group(1).rstrip(".'\"")
        for prefix in ("/app/", "/usr/src/app/", "/home/node/app/", "./", "/"):
            if name.startswith(prefix):
                name = name[len(prefix):]
                break
        if files and name in files:
            hints.append("`{0}` exists in the project but was not copied into the image at that point. "
                         "Add `COPY {0} ./` before the step that needs it.".format(name))
    return _dedupe(hints)


def _normalize(dockerfile: str) -> str:
    """Instructions only, comments and whitespace removed, to spot repeats."""
    return "\n".join(" ".join(l.split()) for l in dockerfile.splitlines()
                     if l.strip() and not l.strip().startswith("#"))


# ------------------------------------------------------------------- loop ---

Validator = Callable[[str], Tuple[bool, str]]


def generate(files: Dict[str, Optional[str]], model: str, host: str, max_attempts: int = 3,
             validate: Optional[Validator] = None, log: Callable[[str], None] = print) -> dict:
    """Ask the model for a Dockerfile; lint it, run `validate` (e.g. a real build),
    and send any failure back until it passes. Returns a result dict."""
    first_prompt = "Write a Dockerfile for this project.\n\n" + build_context(files)
    messages = [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": first_prompt}]
    history: List[dict] = []
    failures: List[str] = []          # one-line notes on what went wrong so far
    seen: Dict[str, str] = {}         # normalized dockerfile -> its failure feedback
    dockerfile = ""
    temperature = 0.2
    for attempt in range(1, max_attempts + 1):
        log("[{}/{}] asking {} ...".format(attempt, max_attempts, model))
        for reask in range(3):
            t0 = time.time()
            reply = ollama_chat(messages, model, host, temperature=temperature)
            dockerfile = extract_dockerfile(reply)
            log("        model answered in {:.1f}s".format(time.time() - t0))
            key = _normalize(dockerfile)
            if key not in seen or reask == 2:
                break
            # Same broken file again: a small model is stuck on its own earlier answer.
            # Start a fresh conversation listing what already failed, sample more freely,
            # and ask again without spending an attempt.
            log("        model repeated a Dockerfile that already failed; restarting conversation")
            temperature = min(temperature + 0.3, 0.9)
            messages = [{"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": first_prompt + "\n\n## Earlier attempts failed\n" +
                         "\n".join("- " + f for f in _dedupe(failures)) +
                         "\nWrite a Dockerfile that avoids every one of these problems."}]

        step = {"attempt": attempt, "dockerfile": dockerfile}
        history.append(step)
        messages.append({"role": "assistant", "content": "```dockerfile\n" + dockerfile + "```"})

        errors, warnings = lint(dockerfile, files)
        step.update(lint_errors=errors, lint_warnings=warnings)
        for w in warnings:
            log("        lint warning: " + w)
        if errors:
            for e in errors:
                log("        lint error: " + e)
            feedback = "The Dockerfile failed review:\n- " + "\n- ".join(errors)
            failures.extend(errors)
        elif validate is None:
            return {"ok": True, "dockerfile": dockerfile, "attempts": history}
        else:
            ok, output = validate(dockerfile)
            step["validation_output"] = output
            if ok:
                log("        validation passed")
                return {"ok": True, "dockerfile": dockerfile, "attempts": history}
            summary = summarize_failure(output)
            hints = diagnose(output, files)
            log("        validation failed:\n" + _indent(summary))
            for h in hints:
                log("        diagnosis: " + h)
            feedback = "Building/running the image failed. Relevant output:\n```\n{}\n```".format(summary)
            if hints:
                feedback += "\n\nDiagnosis:\n- " + "\n- ".join(hints)
            failures.append((hints[-1] if hints else summary.splitlines()[-1])[:300])
        seen[key] = feedback
        earlier = [f for f in _dedupe(failures[:-1]) if f not in feedback]
        if earlier:
            feedback += ("\n\nEarlier attempts also failed for these reasons; make sure none of them "
                         "comes back:\n- " + "\n- ".join(earlier))
        messages.append({"role": "user", "content": feedback +
                         "\n\nFix the problem and reply with the complete corrected Dockerfile only."})
    return {"ok": False, "dockerfile": dockerfile, "attempts": history}


def _indent(s: str) -> str:
    return "\n".join("          " + line for line in s.splitlines())


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Generate a Dockerfile with a local LLM and fix it until it builds.")
    ap.add_argument("project", help="path to the project directory")
    ap.add_argument("-m", "--model", default=DEFAULT_MODEL, help="Ollama model (default: %(default)s)")
    ap.add_argument("--host", default=DEFAULT_OLLAMA, help="Ollama URL (default: %(default)s)")
    ap.add_argument("-n", "--max-attempts", type=int, default=6)
    ap.add_argument("-o", "--output", default="Dockerfile", help="file name inside the project")
    ap.add_argument("-f", "--force", action="store_true", help="overwrite an existing output file")
    ap.add_argument("--engine", help="docker or podman (default: whichever is on PATH)")
    ap.add_argument("--no-build", action="store_true", help="lint only, do not run a build")
    ap.add_argument("--smoke", action="store_true", help="also start the container and check it stays up")
    ap.add_argument("--tag", help="image tag (default: dockergen/<project>:dev)")
    ap.add_argument("--build-timeout", type=int, default=300, help="seconds (default: %(default)s)")
    ap.add_argument("--print-context", action="store_true", help="show what is sent to the model and exit")
    args = ap.parse_args(argv)

    project = os.path.abspath(args.project)
    if not os.path.isdir(project):
        ap.error("not a directory: " + project)
    out_path = os.path.join(project, args.output)
    if os.path.exists(out_path) and not args.force:
        ap.error("{} exists; pass --force or choose -o".format(out_path))

    files = read_project(project)
    if args.print_context:
        print(build_context(files))
        return 0

    tag = args.tag or "dockergen/{}:dev".format(re.sub(r"[^a-z0-9_.-]", "-", os.path.basename(project).lower()))
    validate = None
    if not args.no_build:
        engine = find_engine(args.engine)
        if not engine:
            ap.error("no docker/podman found; install one or pass --no-build")
        scratch = os.path.join(project, ".dockergen.Dockerfile")

        def validate(dockerfile: str) -> Tuple[bool, str]:
            with open(scratch, "w") as fh:
                fh.write(dockerfile)
            print("        {} build -t {} ...".format(engine, tag))
            ok, out = docker_build(engine, project, scratch, tag, args.build_timeout)
            if ok and args.smoke:
                print("        smoke test: running container ...")
                ok, out = smoke_test(engine, tag)
            return ok, out

    try:
        result = generate(files, args.model, args.host, args.max_attempts, validate)
    except RuntimeError as e:
        print("error: {}".format(e), file=sys.stderr)
        return 2
    finally:
        if validate is not None and os.path.exists(os.path.join(project, ".dockergen.Dockerfile")):
            os.remove(os.path.join(project, ".dockergen.Dockerfile"))

    if result["ok"]:
        with open(out_path, "w") as fh:
            fh.write(result["dockerfile"])
        print("\nwrote {} after {} attempt(s)".format(out_path, len(result["attempts"])))
        if not args.no_build:
            size = subprocess.run([engine, "image", "inspect", "-f", "{{.Size}}", tag],
                                  stdout=subprocess.PIPE, text=True).stdout.strip()
            if size.isdigit():
                print("image {} is {:.0f} MB; review the Dockerfile before using it".format(tag, int(size) / 1e6))
        return 0
    print("\nno working Dockerfile after {} attempts; last try:\n".format(args.max_attempts), file=sys.stderr)
    print(result["dockerfile"], file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
