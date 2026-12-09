#!/usr/bin/env python3
"""Self-healing agent for one Kubernetes namespace.

Watches the pods of TARGET_NAMESPACE. When a Deployment's pods fail (CrashLoopBackOff, image
pull errors, OOMKilled, unschedulable, config errors), it collects the evidence (spec, status,
events, logs, rollout history), asks a local LLM (Ollama) for a diagnosis and ONE action from a
fixed allow-list, validates that action, dry-runs it on the API server, applies it, and verifies
that the rollout recovers. Every step is recorded as a Kubernetes Event on the Deployment.

The model never writes kubectl commands or raw patches: it can only pick an action and fill in
typed parameters, which the agent checks against hard limits before building the patch itself.
"""
import copy
import datetime as dt
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from kubernetes import client, config
from kubernetes.client.rest import ApiException

# ------------------------------------------------------------------ config --

NS = os.environ.get("TARGET_NAMESPACE", "demo-apps")
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://ollama:11434").rstrip("/")
MODEL = os.environ.get("MODEL", "qwen2.5:7b")
MODE = os.environ.get("MODE", "auto")                 # auto | dry-run
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "15"))
PENDING_GRACE = int(os.environ.get("PENDING_GRACE_SECONDS", "60"))
VERIFY_SECONDS = int(os.environ.get("VERIFY_SECONDS", "180"))
MAX_ATTEMPTS = int(os.environ.get("MAX_ATTEMPTS", "3"))
MIN_CONFIDENCE = float(os.environ.get("MIN_CONFIDENCE", "0.5"))
MAX_MEMORY = os.environ.get("MAX_MEMORY", "2Gi")      # hard caps for set_resources
MAX_CPU = os.environ.get("MAX_CPU", "2")
LLM_TIMEOUT = int(os.environ.get("LLM_TIMEOUT_SECONDS", "600"))
STABLE_SECONDS = int(os.environ.get("STABLE_SECONDS", "45"))   # healthy this long, no new restarts
MAX_CORRECTIONS = int(os.environ.get("MAX_CORRECTIONS", "2"))  # re-asks when a proposal is rejected
AGENT_NAME = "ai-healing-agent"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("agent")

BAD_WAITING = {"CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "InvalidImageName",
               "CreateContainerConfigError", "CreateContainerError", "RunContainerError"}

ACTIONS = ["rollback", "set_image", "set_resources", "set_probe", "restart", "delete_pod", "escalate"]

# Structured output: Ollama constrains the model's reply to this JSON schema.
DECISION_SCHEMA = {
    "type": "object",
    "properties": {
        "diagnosis": {"type": "string"},
        "action": {"type": "string", "enum": ACTIONS},
        "container": {"type": "string"},
        "image": {"type": "string"},
        "memory_request": {"type": "string"},
        "memory_limit": {"type": "string"},
        "cpu_request": {"type": "string"},
        "cpu_limit": {"type": "string"},
        "probe": {"type": "string", "enum": ["liveness", "readiness"]},
        "probe_path": {"type": "string"},
        "probe_port": {"type": "integer"},
        "reason": {"type": "string"},
        "confidence": {"type": "number"},
    },
    "required": ["diagnosis", "action", "reason", "confidence"],
}

SYSTEM_PROMPT = """You are a careful Kubernetes SRE agent. A Deployment in namespace "{ns}" is failing.
Read the evidence and choose exactly ONE remediation action from this list:

- rollback: revert the Deployment to its previous revision. Best when the failure started with
  the latest revision (new image, changed config) and an earlier revision ran fine.
- set_image: change one container's image. Only when the correct image is obvious (e.g. a typo
  in the tag of a well-known image). Never invent private images.
- set_resources: change one container's memory/cpu requests or limits.
  OOMKilled -> raise memory_limit (about 2x the current limit), keep memory_request <= limit.
  Pending with "Insufficient cpu/memory" -> lower the requests to small realistic values.
- set_probe: fix a liveness or readiness probe's HTTP path/port when events show the probe
  failing (e.g. 404) while the app itself is running. Use a path the app really serves
  (for nginx-like web servers "/" is safe).
- restart: restart the pods (rollout restart). Only for transient failures.
- delete_pod: delete one stuck pod so it is recreated. Only for transient failures.
- escalate: change nothing and ask a human. Use it when the fix needs information you do not
  have (missing Secret or ConfigMap, credentials, application code bugs with no good earlier
  revision), or when you are not confident.

Each action needs its parameters filled in, for example:
  {{"action": "rollback", ...}}                       (no parameters)
  {{"action": "set_image", "container": "web", "image": "nginx:1.27-alpine", ...}}
  {{"action": "set_resources", "container": "worker", "memory_request": "128Mi", "memory_limit": "256Mi", ...}}
  {{"action": "set_resources", "container": "job", "cpu_request": "100m", ...}}
  {{"action": "set_probe", "container": "web", "probe": "liveness", "probe_path": "/", "probe_port": 80, ...}}
  {{"action": "escalate", ...}}                       (no parameters)
An action without its parameters is rejected. The change must differ from the current spec.

Rules:
- Base the decision only on the evidence. Quote the key event or log line in "diagnosis".
- Never create or guess Secrets, passwords or environment values.
- If an earlier attempt is listed as failed, do not repeat it; pick a different action or escalate.
- "container" must be one of the Deployment's container names.
- Units: memory like "256Mi" or "1Gi", cpu like "250m" or "1". Hard caps: memory {max_mem}, cpu {max_cpu}.
- confidence is 0.0-1.0; below {min_conf} the agent escalates anyway.
Reply with JSON only."""


# -------------------------------------------------------------- k8s helpers --

def load_kube():
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()
    return client.CoreV1Api(), client.AppsV1Api()


core, apps = load_kube()


def now():
    return dt.datetime.now(dt.timezone.utc)


def owner_deployment(pod):
    """pod -> ReplicaSet -> Deployment name, or None."""
    for ref in pod.metadata.owner_references or []:
        if ref.kind == "ReplicaSet":
            try:
                rs = apps.read_namespaced_replica_set(ref.name, NS)
            except ApiException:
                return None
            for rref in rs.metadata.owner_references or []:
                if rref.kind == "Deployment":
                    return rref.name
    return None


def pod_problem(pod):
    """Returns (reason, container, detail) if the pod is unhealthy, else None."""
    if pod.metadata.deletion_timestamp:
        return None
    statuses = (pod.status.init_container_statuses or []) + (pod.status.container_statuses or [])
    for cs in statuses:
        waiting = cs.state.waiting if cs.state else None
        last = cs.last_state.terminated if cs.last_state else None
        if last and last.reason == "OOMKilled" and cs.restart_count > 0:
            return "OOMKilled", cs.name, "exit code {} after {} restarts".format(last.exit_code, cs.restart_count)
        if waiting and waiting.reason in BAD_WAITING:
            return waiting.reason, cs.name, (waiting.message or "")[:300]
    if pod.status.phase == "Pending":
        for cond in pod.status.conditions or []:
            if cond.type == "PodScheduled" and cond.status == "False":
                age = (now() - pod.metadata.creation_timestamp).total_seconds()
                if age > PENDING_GRACE:
                    return "Unschedulable", None, (cond.message or "")[:300]
    return None


def describe_probe(p):
    if not p:
        return None
    if p.http_get:
        kind = "httpGet path={} port={}".format(p.http_get.path, p.http_get.port)
    elif p.tcp_socket:
        kind = "tcpSocket port={}".format(p.tcp_socket.port)
    elif p._exec:
        kind = "exec {}".format(p._exec.command)
    else:
        kind = "other"
    return "{} initialDelay={}s period={}s failureThreshold={}".format(
        kind, p.initial_delay_seconds, p.period_seconds, p.failure_threshold)


def describe_env(c):
    """Env var names and where values come from; literal values of secret-looking names are hidden."""
    out = []
    for e in c.env or []:
        if e.value_from and e.value_from.secret_key_ref:
            out.append("{} <- secret {}/{}".format(e.name, e.value_from.secret_key_ref.name, e.value_from.secret_key_ref.key))
        elif e.value_from and e.value_from.config_map_key_ref:
            out.append("{} <- configmap {}/{}".format(e.name, e.value_from.config_map_key_ref.name, e.value_from.config_map_key_ref.key))
        elif re.search(r"pass|secret|token|key", e.name, re.I):
            out.append("{} = <hidden>".format(e.name))
        else:
            out.append("{} = {}".format(e.name, (e.value or "")[:80]))
    for ef in c.env_from or []:
        src = ef.secret_ref or ef.config_map_ref
        out.append("envFrom {} {}".format("secret" if ef.secret_ref else "configmap", src.name))
    return out


def describe_container(c):
    r = c.resources
    return {
        "name": c.name,
        "image": c.image,
        "command": c.command,
        "args": c.args,
        "ports": [p.container_port for p in c.ports or []],
        "requests": (r.requests if r else None) or {},
        "limits": (r.limits if r else None) or {},
        "livenessProbe": describe_probe(c.liveness_probe),
        "readinessProbe": describe_probe(c.readiness_probe),
        "env": describe_env(c),
    }


def revisions(deploy):
    """Deployment's ReplicaSets, oldest first: [(revision, rs)]."""
    sel = ",".join("{}={}".format(k, v) for k, v in (deploy.spec.selector.match_labels or {}).items())
    out = []
    for rs in apps.list_namespaced_replica_set(NS, label_selector=sel).items:
        if any(o.kind == "Deployment" and o.name == deploy.metadata.name for o in rs.metadata.owner_references or []):
            rev = int((rs.metadata.annotations or {}).get("deployment.kubernetes.io/revision", "0"))
            out.append((rev, rs))
    return sorted(out, key=lambda x: x[0])


def pod_events(pod_name):
    evs = core.list_namespaced_event(NS, field_selector="involvedObject.name={}".format(pod_name)).items
    evs.sort(key=lambda e: e.last_timestamp or e.event_time or e.metadata.creation_timestamp)
    return ["{} {} (x{}): {}".format(e.type, e.reason, e.count or 1, (e.message or "")[:300]) for e in evs[-15:]]


def pod_logs(pod_name, container):
    for previous in (True, False):
        try:
            text = core.read_namespaced_pod_log(pod_name, NS, container=container, previous=previous, tail_lines=40)
            if text and text.strip():          # None for a pod that never started
                return ("previous container" if previous else "current container"), text[-3000:]
        except ApiException:
            continue
    return "none", ""


def record_event(deploy, reason, message, warning=False):
    """Write a Kubernetes Event on the Deployment: the agent's audit trail."""
    ts = now()
    body = client.CoreV1Event(
        metadata=client.V1ObjectMeta(generate_name="{}.".format(deploy.metadata.name), namespace=NS),
        involved_object=client.V1ObjectReference(
            kind="Deployment", name=deploy.metadata.name, namespace=NS, uid=deploy.metadata.uid,
            api_version="apps/v1"),
        reason=reason, message=message[:1000], type="Warning" if warning else "Normal",
        source=client.V1EventSource(component=AGENT_NAME),
        first_timestamp=ts, last_timestamp=ts, count=1,
        reporting_component=AGENT_NAME, reporting_instance=os.environ.get("HOSTNAME", AGENT_NAME),
    )
    try:
        core.create_namespaced_event(NS, body)
    except ApiException as e:
        log.warning("could not record event %s: %s", reason, e.reason)
    log.info("[%s] %s: %s", deploy.metadata.name, reason, message[:300])


# --------------------------------------------------------------------- LLM --

def ask_model(messages):
    body = {
        "model": MODEL,
        "stream": False,
        "format": DECISION_SCHEMA,
        "options": {"temperature": 0, "num_ctx": 8192},
        "messages": messages,
    }
    req = urllib.request.Request(OLLAMA_URL + "/api/chat", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=LLM_TIMEOUT) as r:
        reply = json.load(r)
    return json.loads(reply["message"]["content"]), reply


def build_evidence(deploy, pod, problem, history):
    reason, container, detail = problem
    revs = revisions(deploy)
    pod_state = []
    for cs in (pod.status.container_statuses or []):
        st = cs.state.to_dict() if cs.state else {}
        last = cs.last_state.terminated if cs.last_state else None
        pod_state.append({
            "container": cs.name, "ready": cs.ready, "restarts": cs.restart_count,
            "state": {k: {kk: vv for kk, vv in (v or {}).items() if kk in ("reason", "message", "exit_code")}
                      for k, v in st.items() if v},
            "lastTermination": {"reason": last.reason, "exitCode": last.exit_code} if last else None,
        })
    log_src, logs = pod_logs(pod.metadata.name, container or deploy.spec.template.spec.containers[0].name)
    parts = [
        "## Problem\nDeployment: {}\nPod: {}\nDetected: {}{}\n".format(
            deploy.metadata.name, pod.metadata.name, reason, " (container {})".format(container) if container else "")
        + ("Detail: {}\n".format(detail) if detail else ""),
        "## Deployment spec (current revision)\nreplicas: {}\ncontainers:\n{}".format(
            deploy.spec.replicas,
            json.dumps([describe_container(c) for c in deploy.spec.template.spec.containers], indent=2, default=str)),
        "## Rollout history (oldest first)\n" + "\n".join(
            "revision {}: images {}{}".format(rev, [c.image for c in rs.spec.template.spec.containers],
                                             "  <- current" if i == len(revs) - 1 else "")
            for i, (rev, rs) in enumerate(revs)),
        "## Pod status\nphase: {}\n{}".format(pod.status.phase, json.dumps(pod_state, indent=2, default=str)),
        "## Pod events (oldest first)\n" + ("\n".join(pod_events(pod.metadata.name)) or "none"),
        "## Logs ({}, last 40 lines)\n```\n{}\n```".format(log_src, logs.strip() or "(empty)"),
    ]
    if history:
        parts.append("## Earlier attempts by this agent on this Deployment (all FAILED to fix it)\n"
                     + "\n".join("- {}".format(h) for h in history))
    return "\n\n".join(parts)


# -------------------------------------------------------------- validation --

QTY = re.compile(r"^(\d+(\.\d+)?)(m|Ki|Mi|Gi|Ti|k|M|G)?$")
FACTORS = {None: 1, "m": 1e-3, "k": 1e3, "M": 1e6, "G": 1e9, "Ki": 1024, "Mi": 1024 ** 2, "Gi": 1024 ** 3,
           "Ti": 1024 ** 4}


def qty(s):
    m = QTY.match(str(s).strip())
    if not m:
        raise ValueError("bad quantity {!r}".format(s))
    return float(m.group(1)) * FACTORS[m.group(3)]


class Rejected(Exception):
    pass


def build_patch(deploy, decision, problem):
    """Turn a validated decision into a patch. Returns (patch, patch_type, summary) or raises Rejected."""
    action = decision["action"]
    containers = {c.name: c for c in deploy.spec.template.spec.containers}
    name = decision.get("container") or problem[1] or next(iter(containers))
    if action in ("set_image", "set_resources", "set_probe") and name not in containers:
        raise Rejected("container {!r} does not exist (have {})".format(name, list(containers)))
    c = containers.get(name)

    if action == "rollback":
        revs = revisions(deploy)
        if len(revs) < 2:
            raise Rejected("no earlier revision to roll back to")
        template = copy.deepcopy(revs[-2][1].spec.template)
        template.metadata.labels.pop("pod-template-hash", None)
        tpl = client.ApiClient().sanitize_for_serialization(template)
        return ([{"op": "replace", "path": "/spec/template", "value": tpl}], "json",
                "roll back to revision {} (images {})".format(revs[-2][0], [x["image"] for x in tpl["spec"]["containers"]]))

    if action == "set_image":
        image = (decision.get("image") or "").strip()
        if not re.match(r"^[a-z0-9][a-z0-9._/:@-]{1,250}$", image):
            raise Rejected("invalid image {!r}".format(image))
        if image == c.image:
            raise Rejected("image is unchanged")
        return ({"spec": {"template": {"spec": {"containers": [{"name": name, "image": image}]}}}}, "strategic",
                "set image of {} to {}".format(name, image))

    if action == "set_resources":
        res = {"requests": {}, "limits": {}}
        for field, (section, key, cap) in {
            "memory_request": ("requests", "memory", MAX_MEMORY), "memory_limit": ("limits", "memory", MAX_MEMORY),
            "cpu_request": ("requests", "cpu", MAX_CPU), "cpu_limit": ("limits", "cpu", MAX_CPU),
        }.items():
            v = (decision.get(field) or "").strip()
            if not v:
                continue
            try:
                if qty(v) <= 0 or qty(v) > qty(cap):
                    raise Rejected("{}={} is outside (0, {}]".format(field, v, cap))
            except ValueError as e:
                raise Rejected(str(e))
            res[section][key] = v
        if not res["requests"] and not res["limits"]:
            raise Rejected("set_resources without any value")
        cur = c.resources
        merged_req = dict((cur.requests if cur else None) or {}, **res["requests"])
        merged_lim = dict((cur.limits if cur else None) or {}, **res["limits"])
        for k in ("memory", "cpu"):
            if k in merged_req and k in merged_lim and qty(merged_req[k]) > qty(merged_lim[k]):
                if k in res["limits"]:
                    raise Rejected("{} request {} exceeds limit {}".format(k, merged_req[k], merged_lim[k]))
                merged_req[k] = merged_lim[k]          # lowering a limit below the request: lower both
        if problem[0] == "OOMKilled":
            old = ((cur.limits if cur else None) or {}).get("memory")
            new = merged_lim.get("memory")
            if old and (not new or qty(new) <= qty(old)):
                raise Rejected("OOMKilled needs a higher memory limit than {}".format(old))
        resources = {k: v for k, v in {"requests": merged_req, "limits": merged_lim}.items() if v}
        return ({"spec": {"template": {"spec": {"containers": [{"name": name, "resources": resources}]}}}},
                "strategic", "set resources of {} to {}".format(name, resources))

    if action == "set_probe":
        which = decision.get("probe") or "liveness"
        probe = c.liveness_probe if which == "liveness" else c.readiness_probe
        if not probe or not probe.http_get:
            raise Rejected("{} has no HTTP {} probe to fix".format(name, which))
        path = (decision.get("probe_path") or "").strip() or probe.http_get.path
        port = decision.get("probe_port") or probe.http_get.port
        if path == probe.http_get.path and str(port) == str(probe.http_get.port):
            raise Rejected("set_probe must change the probe: it already is GET {} on port {}; give a "
                           "probe_path the app serves".format(path, port))
        if not path.startswith("/") or len(path) > 200:
            raise Rejected("invalid probe path {!r}".format(path))
        if isinstance(port, int) and not 0 < port < 65536:
            raise Rejected("invalid probe port {}".format(port))
        probe_precheck(deploy.metadata.name, c, path, port)
        key = "livenessProbe" if which == "liveness" else "readinessProbe"
        return ({"spec": {"template": {"spec": {"containers": [
                    {"name": name, key: {"httpGet": {"path": path, "port": port}}}]}}}}, "strategic",
                "set {} probe of {} to GET {} on port {}".format(which, name, path, port))

    if action == "restart":
        return ({"spec": {"template": {"metadata": {"annotations": {
                    "kubectl.kubernetes.io/restartedAt": now().isoformat()}}}}}, "strategic", "rollout restart")

    raise Rejected("unsupported action {}".format(action))


def probe_precheck(deploy_name, container, path, port):
    """Try the proposed probe against the running pods before applying it. An HTTP error answer
    rejects the proposal (the model gets the status back); if no pod is reachable right now
    (e.g. it is in back-off), the check is skipped and verification decides."""
    if isinstance(port, str) and not port.isdigit():
        named = {p.name: p.container_port for p in container.ports or [] if p.name}
        if port not in named:
            raise Rejected("probe port {!r} is not a named port of {}".format(port, container.name))
        port = named[port]
    for pod in deployment_pods(deploy_name):
        if not pod.status.pod_ip:
            continue
        url = "http://{}:{}{}".format(pod.status.pod_ip, port, path)
        try:
            with urllib.request.urlopen(url, timeout=3) as r:
                log.info("[%s] probe pre-check %s -> %s", deploy_name, url, r.status)
                return
        except urllib.error.HTTPError as e:
            if e.code >= 400:
                raise Rejected("pre-check: GET {} on port {} of pod {} returned HTTP {}; that path is not "
                               "served".format(path, port, pod.metadata.name, e.code))
            return
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            log.info("[%s] probe pre-check %s unreachable: %s", deploy_name, url, e)
    log.info("[%s] probe pre-check skipped: no pod reachable", deploy_name)


def template_of(d):
    tpl = client.ApiClient().sanitize_for_serialization(d.spec.template)
    (tpl.get("metadata") or {}).get("annotations", {}).pop("kubectl.kubernetes.io/restartedAt", None)
    return tpl


def patch_deployment(deploy, patch, patch_type, dry_run):
    """The client sends a list body as a JSON Patch and a dict body as a strategic merge patch."""
    assert isinstance(patch, list) == (patch_type == "json")
    kwargs = {"dry_run": "All"} if dry_run else {}
    return apps.patch_namespaced_deployment(deploy.metadata.name, NS, patch, **kwargs)


def deployment_pods(deploy_name):
    return [p for p in core.list_namespaced_pod(NS).items
            if owner_deployment(p) == deploy_name and not p.metadata.deletion_timestamp]


def rollout_snapshot(deploy_name):
    """(healthy, restarts per pod, deployment). Healthy = rollout finished and every pod ready with
    no problem. Restart counts let the caller notice a crash-looping pod that looks Ready for a moment."""
    d = apps.read_namespaced_deployment(deploy_name, NS)
    st, want = d.status, d.spec.replicas or 0
    done = (st.observed_generation or 0) >= d.metadata.generation and \
        (st.updated_replicas or 0) == want and (st.available_replicas or 0) == want and (st.replicas or 0) == want
    pods = deployment_pods(deploy_name)
    ok = done and bool(pods) and all(
        not pod_problem(p) and all(cs.ready for cs in p.status.container_statuses or []) for p in pods)
    restarts = {p.metadata.name: sum(cs.restart_count for cs in p.status.container_statuses or []) for p in pods}
    return ok, restarts, d


def check_verifications():
    """Advance every pending verification without blocking: a fix succeeds once the Deployment has
    been healthy with no new restarts for STABLE_SECONDS, and fails at its deadline."""
    for name, v in list(state.verifying.items()):
        try:
            ok, restarts, d = rollout_snapshot(name)
        except ApiException as e:
            if e.status == 404:
                state.verifying.pop(name)
            continue
        t = time.time()
        if not ok or restarts != v["restarts"]:
            v["stable_since"] = t if ok else None
            v["restarts"] = restarts
        elif v["stable_since"] and t - v["stable_since"] >= STABLE_SECONDS:
            state.verifying.pop(name)
            state.history.pop(name, None)
            record_event(d, "AIRemediationSucceeded", "{}: rollout complete, {}/{} replicas available and stable "
                         "for {}s".format(v["what"], d.status.available_replicas, d.spec.replicas, STABLE_SECONDS))
            continue
        if t > v["deadline"]:
            state.verifying.pop(name)
            detail = "not healthy after {}s (available {}/{})".format(
                VERIFY_SECONDS, d.status.available_replicas or 0, d.status.replicas or 0)
            state.history.setdefault(name, []).append("{} -> applied ({}), but {}".format(v["summary"], v["what"], detail))
            record_event(d, "AIRemediationFailed", "{}: {}".format(v["what"], detail), warning=True)


# ------------------------------------------------------------------- agent --

class State:
    def __init__(self):
        self.seen = {}          # deployment -> consecutive polls with a problem
        self.history = {}       # deployment -> [failed attempt summaries]
        self.parked = {}        # deployment -> generation at which we escalated / proposed
        self.verifying = {}     # deployment -> pending verification of an applied fix
        self.first_seen = {}    # deployment -> when the current problem was first noticed
        self.last_loop = time.time()


state = State()


def handle(deploy, pod, problem):
    name = deploy.metadata.name
    history = state.history.setdefault(name, [])
    if len(history) >= MAX_ATTEMPTS:
        record_event(deploy, "NeedsHuman", "{} attempts did not fix {}; stopping. Last problem: {}".format(
            len(history), problem[0], problem[2]), warning=True)
        state.parked[name] = deploy.metadata.generation
        return

    evidence = build_evidence(deploy, pod, problem, history)
    record_event(deploy, "AIDiagnosisStarted", "{} on pod {}; asking {}".format(problem[0], pod.metadata.name, MODEL))
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT.format(ns=NS, max_mem=MAX_MEMORY, max_cpu=MAX_CPU,
                                                           min_conf=MIN_CONFIDENCE)},
        {"role": "user", "content": evidence},
    ]
    for round_ in range(MAX_CORRECTIONS + 1):
        t0 = time.time()
        try:
            decision, _ = ask_model(messages)
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as e:
            log.error("model call failed: %s", e)
            return
        took = time.time() - t0
        log.info("[%s] model decided in %.0fs: %s", name, took, json.dumps(decision))
        summary = "{}: {} (confidence {:.2f})".format(decision["action"], decision.get("diagnosis", "")[:400],
                                                      decision.get("confidence", 0))

        if decision["action"] == "escalate" or decision.get("confidence", 0) < MIN_CONFIDENCE:
            record_event(deploy, "NeedsHuman", "Diagnosis: {} | Why no automatic fix: {}".format(
                decision.get("diagnosis", ""), decision.get("reason", "low confidence")), warning=True)
            state.parked[name] = deploy.metadata.generation
            return
        if decision["action"] == "delete_pod":
            if MODE == "auto":
                core.delete_namespaced_pod(pod.metadata.name, NS)
            record_event(deploy, "AIRemediation", "{} | action: delete pod {}{}".format(
                decision["diagnosis"], pod.metadata.name, "" if MODE == "auto" else " (dry-run, not applied)"))
            return

        try:
            patch, ptype, what = build_patch(deploy, decision, problem)
            result = patch_deployment(deploy, patch, ptype, dry_run=True)    # server-side validation
            if template_of(result) == template_of(deploy) and decision["action"] != "restart":
                raise Rejected("the change would not modify the Deployment")
            break
        except (Rejected, ApiException) as e:
            why = str(e) if isinstance(e, Rejected) else "API server dry-run failed: {}".format(e.reason)
            record_event(deploy, "AIRemediationRejected", "Model proposed {}: {}".format(decision["action"], why),
                         warning=True)
            if round_ == MAX_CORRECTIONS:
                history.append("{} -> rejected: {}".format(summary, why))
                return
            messages.append({"role": "assistant", "content": json.dumps(decision)})
            messages.append({"role": "user", "content": "The agent rejected that proposal: {}. Reply with a "
                             "corrected decision, with all parameters filled in, or escalate.".format(why)})

    if MODE != "auto":
        record_event(deploy, "AIRemediationProposed", "Diagnosis: {} | Proposed: {} (dry-run passed, not applied)".format(
            decision["diagnosis"], what))
        state.parked[name] = deploy.metadata.generation
        return

    patch_deployment(deploy, patch, ptype, dry_run=False)
    record_event(deploy, "AIRemediation", "Diagnosis: {} | Action: {} | Confidence {:.2f}".format(
        decision["diagnosis"], what, decision.get("confidence", 0)))
    state.verifying[name] = {"deadline": time.time() + VERIFY_SECONDS, "what": what, "summary": summary,
                             "stable_since": None, "restarts": None}


def poll_once():
    check_verifications()
    problems = {}
    for pod in core.list_namespaced_pod(NS).items:
        p = pod_problem(pod)
        if not p:
            continue
        dname = owner_deployment(pod)
        if dname and dname not in problems and dname not in state.verifying:
            problems[dname] = (pod, p)

    for dname in list(state.seen):
        if dname not in problems:
            state.seen.pop(dname)          # recovered on its own (or a fix is being verified)
            state.first_seen.pop(dname, None)

    ready = []
    for dname, (pod, p) in problems.items():
        deploy = apps.read_namespaced_deployment(dname, NS)
        parked_gen = state.parked.get(dname)
        if parked_gen is not None:
            if parked_gen == deploy.metadata.generation:
                continue                    # waiting for a human to change the Deployment
            state.parked.pop(dname)         # someone changed it: start fresh
            state.history.pop(dname, None)
        state.seen[dname] = state.seen.get(dname, 0) + 1
        state.first_seen.setdefault(dname, time.time())
        if state.seen[dname] >= 2:          # must persist across two polls
            ready.append((len(state.history.get(dname, [])), state.first_seen[dname], dname, deploy, pod, p))

    # The model is the bottleneck (one CPU-bound call at a time), so diagnose ONE Deployment per
    # poll: fewest failed attempts first, then the oldest problem. Applied fixes are verified in
    # the background by check_verifications, so one stubborn Deployment cannot starve the rest.
    if ready:
        _, _, dname, deploy, pod, p = min(ready, key=lambda r: r[:2])
        log.info("[%s] problem on pod %s: %s %s", dname, pod.metadata.name, p[0], p[2][:120])
        try:
            handle(deploy, pod, p)
        except Exception as e:  # noqa: BLE001 - a bug on one Deployment must not block the others
            log.exception("[%s] handling failed", dname)
            state.history.setdefault(dname, []).append("agent error: {}".format(e))
        state.seen.pop(dname, None)
        state.first_seen.pop(dname, None)


class Health(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        stale = time.time() - state.last_loop > max(120, POLL_SECONDS * 4) + LLM_TIMEOUT
        self.send_response(500 if stale else 200)
        self.end_headers()
        self.wfile.write(b"stale" if stale else b"ok")

    def log_message(self, *args):
        pass


def warm_up():
    """Load the model into memory so the first incident is not slowed down by a cold start."""
    while True:
        try:
            req = urllib.request.Request(OLLAMA_URL + "/api/generate", json.dumps(
                {"model": MODEL, "prompt": "ok", "stream": False, "options": {"num_predict": 1}}).encode(),
                {"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=LLM_TIMEOUT).read()
            log.info("model %s is loaded", MODEL)
            return
        except Exception as e:  # noqa: BLE001 - Ollama may still be pulling the model
            log.info("waiting for model %s at %s: %s", MODEL, OLLAMA_URL, e)
            time.sleep(15)


def main():
    threading.Thread(target=lambda: ThreadingHTTPServer(("0.0.0.0", 8080), Health).serve_forever(),
                     daemon=True).start()
    log.info("watching namespace %s, model %s at %s, mode=%s", NS, MODEL, OLLAMA_URL, MODE)
    warm_up()
    while True:
        state.last_loop = time.time()
        try:
            poll_once()
        except ApiException as e:
            log.error("Kubernetes API error: %s %s", e.status, e.reason)
        except Exception:  # noqa: BLE001 - keep the agent alive, log the bug
            log.exception("unexpected error in poll loop")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
