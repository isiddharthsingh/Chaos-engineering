#!/usr/bin/env bash
# Install what chaosagent needs into an existing cluster on any cloud:
# Kyverno (the admission guardrails), Chaos Mesh (the fault engine, which also
# drives VMs through chaosd), the chaosagent RBAC tiers and policy bundle, and
# the opt-in label on the namespaces you name.
#
# The same steps work on EKS, AKS, GKE and on-prem clusters: everything the
# agent touches is in-cluster, so the only per-provider difference is where the
# container runtime's socket lives for Chaos Mesh's daemon.
#
# Usage:
#   scripts/install-cluster.sh --context CTX --provider eks|aks|gke|onprem|kind \
#       [--namespace NS ...] [--vm-namespace NS ...] [--with-k6] [--socket-path PATH]
#       [--kyverno-replicas N]
#
#   --namespace     a workload namespace to opt in (labelled chaos-enabled=true,
#                   experimenter Role applied). Repeatable.
#   --vm-namespace  a namespace that will hold PhysicalMachine objects for a VM
#                   group (opted in the same way, plus the one `use` grant VM
#                   faults need). Repeatable. Register machines with
#                   scripts/add-vm.sh.
#   --with-k6       also install the k6 operator, its admission policies and the
#                   scenario script in each workload namespace (load tests).
#   --socket-path   override the container runtime socket (e.g. k3s:
#                   /run/k3s/containerd/containerd.sock).
#   --kyverno-replicas
#                   how many Kyverno admission pods to run (default 3; 1 with
#                   --provider kind, where there is one node and little memory).
#                   Faults are refused while none is running, and so are the
#                   cluster's own HPA updates.
#
# Prometheus is not installed: point chaosagent at the one the cluster already
# has (Amazon Managed Prometheus, Azure Monitor managed Prometheus, Google
# Managed Prometheus or your own) with --prom-url.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONTEXT=""
PROVIDER=""
SOCKET_PATH=""
WITH_K6=0
KYVERNO_REPLICAS=""
KYVERNO_VERSION=v1.13.4
NAMESPACES=()
VM_NAMESPACES=()

die() { echo "error: $*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --context) CONTEXT="${2:?}"; shift 2 ;;
    --provider) PROVIDER="${2:?}"; shift 2 ;;
    --namespace) NAMESPACES+=("${2:?}"); shift 2 ;;
    --vm-namespace) VM_NAMESPACES+=("${2:?}"); shift 2 ;;
    --socket-path) SOCKET_PATH="${2:?}"; shift 2 ;;
    --with-k6) WITH_K6=1; shift ;;
    --kyverno-replicas) KYVERNO_REPLICAS="${2:?}"; shift 2 ;;
    -h|--help) sed -n '2,/^set -euo/p' "$0" | sed '$d'; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

[[ -n "${CONTEXT}" ]] || die "--context is required: the kubeconfig context of the cluster to install into"
case "${PROVIDER}" in
  eks|aks|gke|onprem|kind) ;;
  *) die "--provider must be one of: eks aks gke onprem kind" ;;
esac
# EKS (AL2023, Bottlerocket), AKS, GKE (COS, Ubuntu) and kind all run
# containerd at the standard path. GKE Autopilot cannot run Chaos Mesh's
# privileged daemon at all: use a Standard cluster.
SOCKET_PATH="${SOCKET_PATH:-/run/containerd/containerd.sock}"
if [[ -z "${KYVERNO_REPLICAS}" ]]; then
  if [[ "${PROVIDER}" == "kind" ]]; then KYVERNO_REPLICAS=1; else KYVERNO_REPLICAS=3; fi
fi
[[ "${KYVERNO_REPLICAS}" =~ ^[1-9]$ ]] || die "--kyverno-replicas must be a number from 1 to 9"

for ns in "${NAMESPACES[@]+"${NAMESPACES[@]}"}" "${VM_NAMESPACES[@]+"${VM_NAMESPACES[@]}"}"; do
  [[ "${ns}" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ ]] || die "namespace '${ns}' is not a DNS label"
  [[ "${ns}" != "chaos-agent-system" ]] || die "the agent's own namespace cannot be a target"
done
for ns in "${VM_NAMESPACES[@]+"${VM_NAMESPACES[@]}"}"; do
  for workload in "${NAMESPACES[@]+"${NAMESPACES[@]}"}"; do
    [[ "${ns}" != "${workload}" ]] || die "'${ns}' is both a workload and a VM namespace; a namespace holds one or the other"
  done
done

k() { kubectl --context "${CONTEXT}" "$@"; }
h() { helm --kube-context "${CONTEXT}" "$@"; }

WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT

# Kyverno refreshes API discovery on a delay after a CRD lands, and while its
# pod restarts every write its webhook gates fails. Retry instead of failing.
# Never pipe a manifest into this: the first attempt would read all of it.
k_retry() {
  for _ in 1 2 3 4 5 6; do
    if k "$@"; then return 0; fi
    echo "   (kyverno not ready yet; retrying in 10s)"
    sleep 10
  done
  die "failed after retries: kubectl $*"
}

# The experimenter Role, rendered into one namespace.
apply_experimenter_role() { # namespace
  sed "s/namespace: boutique$/namespace: $1/" "${ROOT}/config/rbac/02-experimenter-role.yaml" \
    >"${WORK}/experimenter-role.yaml"
  k_retry apply -f "${WORK}/experimenter-role.yaml"
}

opt_in() { # namespace
  k create namespace "$1" --dry-run=client -o yaml | k apply -f -
  k label namespace "$1" chaos-enabled=true --overwrite
  apply_experimenter_role "$1"
}

echo ">> installing into context '${CONTEXT}' (${PROVIDER})"
k cluster-info >/dev/null || die "cannot reach the cluster through context '${CONTEXT}'"
k get --raw /apis/admissionregistration.k8s.io/v1 | grep -q '"ValidatingAdmissionPolicy"' \
  || die "Kubernetes 1.30 or newer is required (ValidatingAdmissionPolicy, the guardrails that hold when Kyverno does not)"

# The cluster may already run Kyverno for its owner's own policies: never
# replace another version of it.
kyverno_image="$(k -n kyverno get deploy kyverno-admission-controller --ignore-not-found \
  -o jsonpath='{.spec.template.spec.containers[0].image}')"
if [[ -n "${kyverno_image}" && "${kyverno_image##*:}" != "${KYVERNO_VERSION}" ]]; then
  echo ">> Kyverno is already installed (${kyverno_image}); leaving that version in place"
else
  echo ">> installing Kyverno ${KYVERNO_VERSION} (admission-side guardrails)"
  k apply --server-side --force-conflicts \
    -f "https://github.com/kyverno/kyverno/releases/download/${KYVERNO_VERSION}/install.yaml"
fi
k -n kyverno rollout status deploy/kyverno-admission-controller --timeout=300s
# install.yaml leaves the replica count unset, so this survives a re-run. Only
# ever scale up: the cluster's owner may already run more.
running="$(k -n kyverno get deploy kyverno-admission-controller -o jsonpath='{.spec.replicas}')"
if [[ "${running:-1}" -lt "${KYVERNO_REPLICAS}" ]]; then
  echo ">> running ${KYVERNO_REPLICAS} Kyverno admission pods, so one restarting does not hold up the cluster"
  k -n kyverno scale deploy/kyverno-admission-controller --replicas="${KYVERNO_REPLICAS}"
  k -n kyverno rollout status deploy/kyverno-admission-controller --timeout=300s
fi
if [[ "${KYVERNO_REPLICAS}" -gt 1 ]]; then
  k apply -f "${ROOT}/config/kyverno/admission-pdb.yaml"
fi

echo ">> installing the LitmusChaos ChaosEngine CRD (its admission gate needs the kind)"
k apply --server-side --force-conflicts \
  -f https://raw.githubusercontent.com/litmuschaos/chaos-operator/3.19.0/deploy/crds/chaosengine_crd.yaml
k_retry apply -f "${ROOT}/config/policies/kyverno/chaos/require-chaos-namespace-litmus.yaml"

# The chart makes a new chaosd CA every time it is upgraded. Every certificate
# scripts/add-vm.sh signed would stop working, and Chaos Mesh could no longer
# reach a VM, not even to undo a fault running on it. So a re-run (to opt in one
# more namespace, say) leaves an installed release alone.
if [[ -n "$(h list -n chaos-mesh --deployed --filter '^chaos-mesh$' -q)" ]]; then
  echo ">> Chaos Mesh is already installed; leaving it as it is (--socket-path is not applied)"
else
  echo ">> installing Chaos Mesh (runtime socket ${SOCKET_PATH})"
  h repo add chaos-mesh https://charts.chaos-mesh.org >/dev/null 2>&1 || true
  h repo update chaos-mesh >/dev/null
  h upgrade --install chaos-mesh chaos-mesh/chaos-mesh \
    -n chaos-mesh --create-namespace \
    --set chaosDaemon.runtime=containerd \
    --set chaosDaemon.socketPath="${SOCKET_PATH}" \
    --set dashboard.create=false \
    --wait --timeout 10m
fi

echo ">> applying the admission policies (gates before grants)"
k_retry apply -f "${ROOT}/config/policies/kyverno/cap-replica-change.yaml"
k_retry apply -f "${ROOT}/config/policies/kyverno/cap-hpa-bounds.yaml"
for policy in "${ROOT}"/config/policies/kyverno/chaos/*.yaml; do
  k_retry apply -f "${policy}"
done
# The same limits, enforced by the API server itself: they hold when Kyverno
# does not.
k_retry apply -f "${ROOT}/config/policies/native/guardrails.yaml"

echo ">> applying the chaosagent RBAC tiers"
k apply -f "${ROOT}/config/rbac/00-namespace-and-serviceaccounts.yaml"
k apply -f "${ROOT}/config/rbac/01-observer-clusterrole.yaml"
k apply -f "${ROOT}/config/rbac/03-agent-runtime.yaml"

if [[ "${WITH_K6}" == "1" ]]; then
  echo ">> installing the k6 operator and its admission policies"
  h repo add grafana https://grafana.github.io/helm-charts >/dev/null 2>&1 || true
  h repo update grafana >/dev/null
  h upgrade --install k6-operator grafana/k6-operator \
    -n k6-operator --create-namespace --wait --timeout 5m
  for policy in "${ROOT}"/config/policies/kyverno/load/*.yaml; do
    k_retry apply -f "${policy}"
  done
fi

for ns in "${NAMESPACES[@]+"${NAMESPACES[@]}"}"; do
  echo ">> opting in workload namespace '${ns}'"
  opt_in "${ns}"
  if [[ "${WITH_K6}" == "1" ]]; then
    sed "s/namespace: boutique$/namespace: ${ns}/" "${ROOT}/config/load/k6-scenario-configmap.yaml" \
      | k apply -f -
  fi
done

if [[ ${#VM_NAMESPACES[@]} -gt 0 ]]; then
  echo ">> granting the experimenter the one cluster-wide VM permission (\`use\`, no writes)"
  k apply -f "${ROOT}/config/rbac/04-experimenter-machines.yaml"
  for ns in "${VM_NAMESPACES[@]}"; do
    echo ">> opting in VM namespace '${ns}' (register machines with scripts/add-vm.sh)"
    opt_in "${ns}"
  done
fi

cat <<EOF
>> done. Register this cluster as a target, for example:
   {"id": "<id>", "kind": "kubernetes", "provider": "${PROVIDER}",
    "kube_context": "${CONTEXT}", "environment": "dev|staging",
    "allowed_namespaces": [...], "credential": {"service_account": "agent-experimenter"}}
EOF
