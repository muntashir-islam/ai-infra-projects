#!/usr/bin/env bash
# Copy a locally built image into CRI-O's image store on multipass cluster nodes, for
# clusters without a registry. Pods then use it with imagePullPolicy: IfNotPresent.
# Usage: scripts/load-image.sh localhost/llm-chat-ui:0.1.0 [node ...]   (default: k8s-worker1)
set -euo pipefail
IMAGE="$1"; shift
NODES=("$@"); [ ${#NODES[@]} -eq 0 ] && NODES=(k8s-worker1)
ENGINE="${ENGINE:-podman}"
TAR="$(mktemp -t image).tar"
trap 'rm -f "$TAR"' EXIT

"$ENGINE" save --format docker-archive -o "$TAR" "$IMAGE"
for node in "${NODES[@]}"; do
  echo "==> $node"
  multipass exec "$node" -- bash -c 'command -v skopeo >/dev/null || (sudo apt-get update -qq && sudo apt-get install -y -qq skopeo >/dev/null)'
  multipass transfer "$TAR" "$node:/tmp/image.tar"
  multipass exec "$node" -- sudo skopeo copy --quiet "docker-archive:/tmp/image.tar" "containers-storage:$IMAGE"
  multipass exec "$node" -- rm -f /tmp/image.tar
  multipass exec "$node" -- sudo crictl images | grep -F "${IMAGE%:*}"
done
