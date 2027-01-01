#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
context=${1:?请指定本地 kubectl context}
mode=${2:?请指定 enable 或 disable}
ns=jobcopilot-lab
cluster() { kubectl --context "$context" "$@"; }
lab() { cluster -n "$ns" "$@"; }
charts() { helm --kube-context "$context" -n "$ns" "$@"; }

owner=$(cluster get namespace "$ns" -o jsonpath='{.metadata.labels.jobcopilot-lab}')
[[ "$owner" == true ]] || { echo "请先部署固定副本" >&2; exit 1; }
case "$mode" in
  disable)
    lab delete hpa api worker --ignore-not-found
    lab scale deployment/api --replicas=2
    lab scale deployment/worker --replicas=5
    exit 0
    ;;
  enable) ;;
  *) echo "仅支持 enable 或 disable" >&2; exit 1 ;;
esac

# 聚合 API 在整个集群唯一，禁止替换其他发布注册的服务。
check_owner() {
  local existing
  existing=$(cluster get apiservice "$1" --ignore-not-found \
    -o jsonpath='{.spec.service.namespace}/{.metadata.annotations.meta\.helm\.sh/release-name}')
  if [[ -n "$existing" && "$existing" != "$ns/$2" ]]; then
    echo "$1 已由 $existing 管理，需使用独立试验集群" >&2
    exit 1
  fi
}

for app in api worker; do
  lab rollout status "deployment/$app" --timeout=3m
done
check_owner v1beta1.external.metrics.k8s.io lab-adapter
cpu_api=$(cluster get apiservice v1beta1.metrics.k8s.io --ignore-not-found -o name)
if [[ -z "$cpu_api" ]]; then
  charts upgrade --install lab-metrics-server metrics-server --version 3.14.0 \
    --repo https://kubernetes-sigs.github.io/metrics-server/ --wait --timeout 3m
fi
cluster wait --for=condition=Available apiservice/v1beta1.metrics.k8s.io --timeout=2m

repo=https://prometheus-community.github.io/helm-charts
lab apply -k metrics
lab rollout status deployment/prometheus --timeout=3m
charts upgrade --install lab-state kube-state-metrics --repo "$repo" --version 9.2.0 \
  -f metrics/state.yaml --wait --timeout 3m
charts upgrade --install lab-adapter prometheus-adapter --repo "$repo" --version 5.5.0 \
  -f metrics/adapter.yaml --wait --timeout 3m
cluster wait --for=condition=Available apiservice/v1beta1.external.metrics.k8s.io --timeout=2m

# 两个队列都必须返回实际样本。空队列的 0 合法，空列表不合法。
await_samples() {
  local path=$1
  for ((i=0; i<24; i++)); do
    if cluster get --raw "$path" --request-timeout=5s | python3 -c '
import json, sys
items = json.load(sys.stdin)["items"]
if "external.metrics" in sys.argv[1]:
    ok = len(items) == 1 and "value" in items[0]
else:
    ok = len(items) >= 2 and all(any("cpu" in c["usage"] for c in pod["containers"]) for pod in items)
sys.exit(0 if ok else 1)
' "$path" 2>/dev/null; then
      return 0
    fi
    sleep 5
  done
  echo "缺少指标 $path，未应用 HPA" >&2
  return 1
}
await_samples "/apis/metrics.k8s.io/v1beta1/namespaces/$ns/pods?labelSelector=app%3Dapi"
for queue in chat index; do
  await_samples "/apis/external.metrics.k8s.io/v1beta1/namespaces/$ns/jobcopilot_queue_ready?labelSelector=queue%3Djobcopilot.jobs.project-$queue"
done

# 仅修改客户端 apply 的历史记录，交接时不触碰当前副本数。
for app in api worker; do
  lab get "deployment/$app" -o json | python3 -c '
import json, sys
last = json.loads(json.load(sys.stdin)["metadata"]["annotations"]["kubectl.kubernetes.io/last-applied-configuration"])
last["spec"].pop("replicas", None)
print(json.dumps(last))
' | lab apply set-last-applied -f -
done
lab apply -k hpa
lab get hpa
