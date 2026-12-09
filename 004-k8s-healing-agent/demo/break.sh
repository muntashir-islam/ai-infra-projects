#!/usr/bin/env bash
# Create the demo failures in the agent's target namespace.
#   demo/break.sh            all five scenarios
#   demo/break.sh 1 3        only scenarios 1 and 3
#   demo/break.sh reset      delete all demo workloads
set -euo pipefail
cd "$(dirname "$0")"
NS="${NS:-demo-apps}"
k() { kubectl -n "$NS" "$@"; }

if [ "${1:-}" = "reset" ]; then
  k delete deployment web-frontend report-worker api-gateway payments batch-analytics --ignore-not-found
  exit 0
fi
SCENARIOS=("$@"); [ ${#SCENARIOS[@]} -eq 0 ] && SCENARIOS=(1 2 3 4 5)

for s in "${SCENARIOS[@]}"; do
  f=$(ls scenarios/"$s"-*.yaml)
  case "$s" in
    1)  # healthy release first, then a bad one
        k apply -f "$f"
        k rollout status deploy/web-frontend --timeout=120s
        k set image deploy/web-frontend nginx=docker.io/library/nginx:1.27-alpinee
        k annotate deploy/web-frontend kubernetes.io/change-cause="release 2: bump nginx" --overwrite
        echo "scenario 1: web-frontend rolled out a bad image tag" ;;
    *)  k apply -f "$f"
        echo "scenario $s: applied $(basename "$f")" ;;
  esac
done
echo
echo "watch the agent:  kubectl -n $NS get events --field-selector source=ai-healing-agent -w"
