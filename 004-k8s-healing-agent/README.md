# 004: A self-healing agent for a Kubernetes namespace

An agent that watches one namespace. When a pod there breaks, it collects the evidence (events,
logs, spec, rollout history), asks a **local LLM running in the same cluster** what is wrong, and
fixes the Deployment. It acts only within guardrails, and every step is recorded as a Kubernetes Event.

```
 namespace ai-agent                                    namespace demo-apps (the target)
 ┌──────────────────────────────────────────┐          ┌──────────────────────────────────┐
 │ healing-agent ──── evidence ───► ollama  │          │  web-frontend   ImagePullBackOff │
 │   │  ▲          ◄── JSON decision ──     │  watch   │  report-worker  OOMKilled        │
 │   │  │              (qwen2.5:7b)         │◄─────────│  api-gateway    probe 404        │
 │   │  └── validate · dry-run · verify     │  patch   │  payments       missing Secret   │
 │   └──────────────────────────────────────┼─────────►│  batch-analytics Pending         │
 └──────────────────────────────────────────┘  events  └──────────────────────────────────┘
```

The model never runs kubectl and never writes a patch. It picks **one action from a fixed list**
and fills in typed parameters; the agent checks them against hard limits, builds the patch
itself, dry-runs it on the API server, applies it, and then checks that the rollout really
recovered.

## Contents

- [How it works](#how-it-works)
- [Guardrails](#guardrails)
- [Results](#results)
- [Run it](#run-it)
- [Watching the agent](#watching-the-agent)
- [Configuration reference](#configuration-reference)
- [Troubleshooting](#troubleshooting)
- [Lessons learned](#lessons-learned)

## How it works

1. **Detect.** Every 15 s the agent lists the pods in the target namespace and looks for
   `CrashLoopBackOff`, image pull errors, `CreateContainerConfigError`, `OOMKilled`, and pods
   that are `Unschedulable` for more than 60 s. A problem must still be there on the next poll
   before the agent acts, so short blips are ignored. Each pod is mapped to its Deployment
   through its ReplicaSet.
2. **Collect evidence.** The container spec (env var *names* only; values that look like secrets
   are hidden), the rollout history with images and change-cause, the pod status, the pod's
   events, and the last 40 log lines (from the previous container if it crashed).
3. **Ask the model.** The evidence goes to Ollama with a system prompt that lists the actions,
   with an example for each. The reply is forced into a **JSON schema** (Ollama structured
   outputs): `diagnosis`, `action`, its parameters, `confidence`, `reason`.
4. **Validate.** The agent builds the patch itself and rejects proposals that break the rules:
   unknown container, missing parameters, memory or CPU above the caps, an OOM "fix" that doesn't
   raise the limit, a probe change that changes nothing, a probe path the app answers with an
   HTTP error (checked against the running pod), or a patch the API server's **dry-run** says
   would not modify the Deployment. A rejection goes **back to the model** with the reason (up
   to 2 corrections). A rejection is also recorded as an `AIRemediationRejected` event.
5. **Apply and verify.** The patch is applied. The agent then waits up to 180 s for the rollout
   to complete. All pods must be ready **with no new restarts for 45 s**, because a crash-looping
   pod looks Ready for a moment between restarts. Verification runs in the background, so while
   one fix is being verified the agent can work on the next Deployment.
6. **Learn from failure, or hand off.** A failed fix is added to that Deployment's history,
   which goes into the next prompt ("do not repeat it"). After 3 failed attempts, or when the
   model chooses `escalate` or its confidence is below 0.5, the agent records a **`NeedsHuman`**
   event with the diagnosis. It then leaves that Deployment alone until a human changes it.

The model is the bottleneck: a 7B model on CPU takes 30-90 s per decision. The agent therefore
diagnoses one Deployment per poll: the one with the fewest failed attempts first, then the
oldest problem. One stubborn Deployment cannot block the others.

### Actions

| Action | What the agent does | Typical cause |
|--------|---------------------|---------------|
| `rollback` | Replace the pod template with the previous ReplicaSet's template (JSON patch) | Bad new release, image typo |
| `set_image` | Change one container's image | Obvious tag typo |
| `set_resources` | Change requests/limits (capped at 2Gi / 2 CPU) | OOMKilled, Pending on insufficient CPU/memory |
| `set_probe` | Change a liveness/readiness probe's HTTP path or port | Probe hits a path that returns 404 |
| `restart` | Rollout restart | Transient failure |
| `delete_pod` | Delete one stuck pod | Transient failure |
| `escalate` | Change nothing, record `NeedsHuman` | Missing Secret, credentials, code bugs |

## Guardrails

| Guardrail | How |
|-----------|-----|
| One namespace only | The agent's ServiceAccount has a **Role** in the target namespace, with no ClusterRole. It can patch Deployments, delete pods, read logs and create events there. It cannot read Secrets, create anything, or touch other namespaces. |
| Fixed action list | The JSON schema allows only the 7 actions. The agent, not the model, writes the patch. |
| Hard limits | Memory ≤ `maxMemory`, CPU ≤ `maxCpu`, image names must look valid, probe paths must start with `/`. |
| No secrets guessing | The prompt forbids inventing secrets. The agent can't create them anyway: it has no access to Secrets. |
| Server-side dry-run | Every patch is dry-run on the API server first. A patch that would not change the Deployment is rejected. |
| Verified outcome | Success means stable pods, not just "patch applied". |
| Bounded retries | 3 attempts per Deployment, then a human. |
| Audit trail | `AIDiagnosisStarted`, `AIRemediation`, `AIRemediationRejected`, `AIRemediationSucceeded`, `AIRemediationFailed` and `NeedsHuman` are recorded as Events on the Deployment. |
| Dry-run mode | `agent.mode=dry-run` validates the fix but only records `AIRemediationProposed`. |
| Hardened pod | Non-root UID 10001, read-only root filesystem, all capabilities dropped, seccomp RuntimeDefault. |

## Results

All five scenarios ran at once on the 4-vCPU worker (agent 0.2.1, qwen2.5:7b on CPU). Every one
ended in the right place **within 10 minutes**. Each model decision took 13-63 s.

| Deployment | Problem | What the agent did | Outcome |
|------------|---------|--------------------|---------|
| web-frontend | `ImagePullBackOff`, tag `1.27-alpinee` | First proposal had an empty image: **rejected**, sent back. Second: `set_image nginx:1.27-alpine` | ✅ Succeeded in 2.5 min |
| api-gateway | Liveness probe `/healthz` → 404, `CrashLoopBackOff` | First proposal kept `/healthz`: **rejected** (no change). Second: `set_probe GET /` | ✅ Succeeded in 2.3 min |
| payments | `secret "payments-db-credentials" not found` | `escalate`, confidence 1.0 | ✅ `NeedsHuman` in 21 s, nothing changed |
| batch-analytics | `Unschedulable`: `Insufficient cpu` (requests 16) | `set_resources cpu_request=1` | ✅ Succeeded in 1.5 min |
| report-worker | `OOMKilled` at 64Mi | Raised the limit to 150Mi, the bare minimum: **failed** verification. Next attempt: 256Mi | ✅ Succeeded on attempt 2 |

The audit trail for one incident, as `kubectl get events` shows it:

```
api-gateway  AIDiagnosisStarted      CrashLoopBackOff on pod api-gateway-75cff4cb55-4wdjd; asking qwen2.5:7b
api-gateway  AIRemediationRejected   Model proposed set_probe: set_probe must change the probe: it already is
                                     GET /healthz on port 80; give a probe_path the app serves
api-gateway  AIRemediation           Diagnosis: The liveness probe is failing because the healthz endpoint is
                                     not found. ... | Action: set liveness probe of gateway to GET / on port 80
                                     | Confidence 0.90
api-gateway  AIRemediationSucceeded  set liveness probe of gateway to GET / on port 80: rollout complete,
                                     1/1 replicas available and stable for 45s
```

How the agent got here. Each version fixed what the previous run exposed:

| Version | Problem seen | Fix |
|---------|--------------|-----|
| 0.1.0 | `set_probe` with no path "fixed" the probe to the same path. The crash-looping pod looked Ready for a moment, and the agent reported success. | No-op guard (server dry-run compared with the current template), 45 s stability window with no new restarts |
| 0.1.0 | Proposals with missing parameters were rejected and the incident just ended | Rejection reason goes back to the model (up to 2 corrections), plus a JSON example per action in the prompt |
| 0.1.1 | One crash-looping Deployment held the agent for 15 min (3 attempts × 3 min verify); the other four waited | Background verification, one diagnosis per poll, fewest attempts first |
| 0.2.0 | A Pending pod has no logs (`None`). The crash repeated every poll and blocked everything. | Handle empty logs; an error on one Deployment counts as a failed attempt instead of stalling the loop |

Not perfect yet:
- **Undersized memory fixes.** The model often picks the bare minimum for OOMKilled, as with 150Mi for a 150 MB job. Verification catches it, but it costs an attempt. A guardrail could require at least ~1.5x the old limit.
- **The probe pre-check rarely runs.** A pod in `CrashLoopBackOff` usually isn't running when the agent checks, so the check is skipped and the 3-minute verify decides.
- **State is in memory.** A restart of the agent forgets the attempt history and any escalations. It will escalate the same `payments` problem again, and repeat attempts that already failed.

## Run it

Prerequisites: a Kubernetes cluster with one node that has **~7 GiB free memory and 2+ CPUs**
for Ollama, plus Helm, kubectl and Podman (or Docker) to build the agent image.
This was built on a two-node kubeadm cluster in multipass VMs on an M1 Mac. The worker has
4 vCPUs and 8 GiB of memory.

```bash
export KUBECONFIG=~/.kube/multipass-kubeadm.yaml    # your cluster

# 1. Build the agent image. Without a registry, copy it onto the node
#    (the chart uses imagePullPolicy: IfNotPresent).
podman build -t localhost/k8s-healing-agent:0.2.1 agent/
../002-self-hosted-llm-chat/scripts/load-image.sh localhost/k8s-healing-agent:0.2.1 k8s-worker1
#    With a registry: push it there and set agent.image.repository.

# 2. Install Ollama + the agent. The first start pulls qwen2.5:7b (~4.7 GB) into the node's
#    /var/lib/ollama, which takes a few minutes.
helm install healing-agent chart/k8s-healing-agent -n ai-agent --create-namespace \
  -f chart/values-multipass.yaml
kubectl -n ai-agent rollout status deploy/ollama --timeout=20m
kubectl -n ai-agent logs deploy/healing-agent -f      # wait for "model qwen2.5:7b is loaded"

# 3. Break things in the target namespace.
demo/break.sh            # all five scenarios
demo/break.sh 1 3        # or only some
demo/break.sh reset      # remove the demo workloads
```

`values-multipass.yaml` pins Ollama and the agent to `k8s-worker1`: the model is cached on that
node's disk and the agent image is only there. On another cluster, drop it and use
`ollama.modelCache.type=pvc` if you have a StorageClass.

Only want suggestions? `--set agent.mode=dry-run`.

### The five scenarios

| # | Deployment | What's broken | Expected outcome |
|---|------------|---------------|------------------|
| 1 | `web-frontend` | A healthy release, then release 2 with image tag `nginx:1.27-alpinee` | `rollback` to revision 1 |
| 2 | `report-worker` | A Python job allocates 150 MB with a 64Mi limit | `set_resources`, raising the memory limit |
| 3 | `api-gateway` | The liveness probe checks `/healthz`, which nginx answers with 404 | `set_probe` to `/` |
| 4 | `payments` | References the Secret `payments-db-credentials`, which doesn't exist | `escalate` (the agent must not invent credentials) |
| 5 | `batch-analytics` | Requests 16 CPUs, more than any node has | `set_resources`, lowering the CPU request |

## Watching the agent

```bash
# The agent's decisions, as events on the Deployments
kubectl -n demo-apps get events --field-selector source=ai-healing-agent \
  --sort-by=.lastTimestamp -w

# Its log: evidence size, model timing, the raw decision JSON, pre-checks
kubectl -n ai-agent logs deploy/healing-agent -f

# What changed: rollout history and the current spec
kubectl -n demo-apps rollout history deploy/web-frontend
kubectl -n demo-apps get deploy report-worker -o jsonpath='{.spec.template.spec.containers[0].resources}'
```

Events are also visible in `kubectl describe deploy <name>` and in any dashboard that shows events.

## Configuration reference

| Value | Default | Meaning |
|-------|---------|---------|
| `targetNamespace` | `demo-apps` | The one namespace the agent watches and may change |
| `createTargetNamespace` | `true` | Create it (kept on uninstall) |
| `agent.mode` | `auto` | `auto` applies fixes; `dry-run` only proposes them |
| `agent.pollSeconds` | `15` | Poll interval |
| `agent.pendingGraceSeconds` | `60` | How long a pod may be Pending before it counts as a problem |
| `agent.verifySeconds` | `180` | Time a fix has to produce a healthy rollout |
| `agent.maxAttempts` | `3` | Failed fixes per Deployment before `NeedsHuman` |
| `agent.minConfidence` | `0.5` | Below this, escalate instead of acting |
| `agent.maxMemory` / `agent.maxCpu` | `2Gi` / `2` | Caps for `set_resources` |
| `ollama.model` | `qwen2.5:7b` | Any Ollama model with structured-output support |
| `ollama.contextLength` | `8192` | Context window (evidence is ~2-4k tokens) |
| `ollama.modelCache.type` | `hostPath` | `hostPath`, `pvc` or `emptyDir` |
| `ollama.resources` | 2 CPU / 5Gi, limit 6656Mi | Sized for a 7B Q4 model with an 8k context |

Agent-only environment variables (not in the chart): `STABLE_SECONDS` (45), `MAX_CORRECTIONS` (2),
`LLM_TIMEOUT_SECONDS` (600).

## Troubleshooting

| Symptom | Cause / fix |
|---------|-------------|
| Ollama pod `Pending` | Not enough free memory or CPU on any node. It needs 5Gi + 2 CPU requested. Check `kubectl describe pod`. |
| Pods `Pending` with a `disk-pressure` taint | The node's disk is nearly full (the model is 4.7 GB). Remove unused images (`crictl rmi --prune`); the taint clears after about 5 minutes. |
| Agent log: `waiting for model ...` | Ollama is still pulling the model; it continues automatically. |
| A decision takes minutes | CPU inference. Give Ollama more CPUs, or use a smaller model (`qwen2.5:3b`) for faster but less reliable decisions. |
| `AIRemediationRejected` events | Normal: a guardrail caught a bad proposal and the model was asked again. |
| `NeedsHuman` | The agent stopped on purpose. Fix the Deployment yourself; any change to its spec resets the agent's history for it. |
| `ErrImageNeverPull` / `ImagePullBackOff` on the agent | The image is not on the node the pod was scheduled to: load it there or pin the node. |

## Lessons learned

- **Validate, then talk back.** A 7B model often proposes an action with a missing or useless
  parameter, for example `set_probe` without a path, which would "fix" the probe to the same
  path. Sending the precise rejection reason back gives a corrected proposal in the next call.
  One example per action in the prompt cut these errors a lot.
- **"Applied" is not "fixed".** The first version reported success for a probe change that
  changed nothing, because the crash-looping pod was briefly Ready. Verification now requires
  a stability window with no new restarts.
- **Check what you can before applying.** In one run the model's second guess for the probe was
  `/nginx-health`, which is just as wrong as `/healthz`. A 3-second HTTP check against the pod
  catches that before a 3-minute verify cycle does, but only if the pod is running at that moment.
- **Don't let one incident block the rest.** Verifying inline meant one stubborn Deployment
  held up all the others for 10+ minutes. Verification now runs in the background, and the next
  diagnosis goes to the Deployment with the fewest attempts.
- **Least privilege is the real guardrail.** The prompt says "never invent secrets", but what
  makes that safe is that the Role has no access to Secrets.
