#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
context=${1:?请指定本地 kubectl context}
tag=${2:?请指定本次构建的唯一镜像标签}
[[ "$tag" =~ ^[a-z0-9][a-z0-9-]{0,44}$ && "$tag" != *- ]] || { echo "标签只用小写字母、数字和短横线，最多 45 位" >&2; exit 1; }
ns=jobcopilot-lab
cluster() { kubectl --context "$context" "$@"; }
lab() { cluster -n "$ns" "$@"; }

if [[ -z $(cluster get namespace "$ns" --ignore-not-found -o name) ]]; then
  cluster create namespace "$ns"
  cluster label namespace "$ns" jobcopilot-lab=true
fi
owner=$(cluster get namespace "$ns" -o jsonpath='{.metadata.labels.jobcopilot-lab}')
[[ "$owner" == true ]] || { echo "拒绝接管已有命名空间 $ns" >&2; exit 1; }

# 密码只通过 stdin 写入 Secret，重跑时保留 PVC 对应的原密码。
password() {
  local name="$1-password" value
  value=$(lab get secret "$name" --ignore-not-found -o jsonpath='{.data.password}')
  if [[ -z "$value" ]]; then
    if [[ -n $(lab get pvc "data-$1-0" --ignore-not-found -o name) ]]; then
      echo "已有数据卷，需恢复 $name" >&2
      return 1
    fi
    value=$(openssl rand -hex 24)
    printf %s "$value" | lab create secret generic "$name" --from-file=password=/dev/stdin >&2
    printf %s "$value"
  else
    printf %s "$value" | openssl base64 -d -A
  fi
}

if [[ -z $(lab get secret app-credentials --ignore-not-found -o name) ]]; then
  pg=$(password postgres)
  mq=$(password rabbitmq)
  redis=$(password redis)
  auth=$(openssl rand -hex 32)
  lab create secret generic app-credentials --from-env-file=/dev/stdin <<SECRETS
JOBCOPILOT_DATABASE_URL=postgresql+asyncpg://lab:$pg@postgres:5432/lab
JOBCOPILOT_RABBITMQ_URL=amqp://lab:$mq@rabbitmq:5672/
JOBCOPILOT_PROJECT_REDIS_URL=redis://:$redis@redis:6379/0
JOBCOPILOT_LLM_REDIS_URL=redis://:$redis@redis:6379/0
JOBCOPILOT_AUTH_SECRET=$auth
SECRETS
fi

# HPA 接管后，普通镜像发布也必须省略 replicas。
api_hpa=$(lab get hpa api --ignore-not-found -o name)
worker_hpa=$(lab get hpa worker --ignore-not-found -o name)
if [[ -n "$api_hpa" && -n "$worker_hpa" ]]; then
  apps=scaled-apps
elif [[ -z "$api_hpa" && -z "$worker_hpa" ]]; then
  apps=apps
else
  echo "HPA 不完整，先用 autoscale.sh 修复或回退" >&2
  exit 1
fi

lab apply -k infra
for service in postgres redis rabbitmq; do
  lab rollout status "statefulset/$service" --timeout=5m
done

# 每个版本复用同一 Job。失败时保留现场，不自动删除或重试。
job=migrate-$tag
overlay=$(mktemp -d .release.XXXXXXXX)
trap 'rm -f "$overlay/kustomization.yaml"; rmdir "$overlay"' EXIT
render() {
  cat > "$overlay/kustomization.yaml" <<MANIFEST
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources: [../$1]
images:
  - name: jobcopilot-api
    newTag: "$tag"
  - name: jobcopilot-worker
    newTag: "$tag"
MANIFEST
  if [[ "$1" == migrate ]]; then
    echo "nameSuffix: -$tag" >> "$overlay/kustomization.yaml"
  fi
  kubectl kustomize "$overlay"
}
render migrate | lab apply -f -
for ((i=0; i<165; i++)); do
  status=$(lab get "job/$job" -o jsonpath='{.status.conditions[?(@.status=="True")].type}')
  [[ "$status" == *Complete* ]] && break
  [[ "$status" == *Failed* ]] && break
  sleep 2
done
if [[ "$status" != *Complete* ]]; then
  lab logs "job/$job" >&2 || true
  echo "迁移未成功，停止发布" >&2
  exit 1
fi

render "$apps" | lab apply -f -
for deployment in api worker nginx; do
  lab rollout status "deployment/$deployment" --timeout=6m
done
