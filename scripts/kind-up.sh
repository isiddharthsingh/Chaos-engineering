#!/usr/bin/env bash
# Bring up the local verification rig on kind.
#
# Base (fast, always): a kind cluster, the namespace layout, Kyverno, and the
# chaosagent RBAC + policy bundle. This is enough to live-verify the guardrail
# spine (Phase 0).
#
# Full rig (--with-rig, slower): also installs kube-prometheus-stack (with the
# remote-write receiver k6 reports to), metrics-server (for HPAs), Chaos Mesh,
# k6-operator, OpenCost (the Phase 3 cost signal), and the Online Boutique demo
# app for the chaos, capacity and load-test loops.
#
# The full rig needs roughly 4 GiB of free memory in the Docker VM; when the
# VM is over-committed the node SystemOOM-kills Prometheus and Kyverno.
#
# Usage: scripts/kind-up.sh [--with-rig]
set -euo pipefail

CLUSTER="${CHAOSAGENT_CLUSTER:-chaosagent}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WITH_RIG=0
[[ "${1:-}" == "--with-rig" ]] && WITH_RIG=1

# Kyverno refreshes API discovery on a delay after a CRD lands (a policy naming
# the new kind is rejected until then), and while its pod restarts every write
# its webhook gates fails with "failed calling webhook". Retry instead of
# failing the bring-up.
kubectl_with_retry() { # kubectl args...
  for _ in 1 2 3 4 5 6; do
    if kubectl "$@"; then return 0; fi
    echo "   (kyverno not ready yet — discovery or webhook; retrying in 10s)"
    sleep 10
  done
  echo "failed after retries: kubectl $*"
  return 1
}
apply_policy_with_retry() { # file
  kubectl_with_retry apply -f "$1"
}

echo ">> creating kind cluster '${CLUSTER}'"
if ! kind get clusters | grep -qx "${CLUSTER}"; then
  kind create cluster --name "${CLUSTER}" --wait 120s
fi
kubectl config use-context "kind-${CLUSTER}"

echo ">> creating namespaces"
kubectl create namespace boutique --dry-run=client -o yaml | kubectl apply -f -
# The opt-in label that gates chaos. boutique is enabled; 'unlabelled' is not.
kubectl label namespace boutique chaos-enabled=true --overwrite
kubectl create namespace unlabelled --dry-run=client -o yaml | kubectl apply -f -

echo ">> installing Kyverno (admission-side guardrails)"
# Server-side apply: Kyverno's CRDs exceed the 262144-byte client-side
# last-applied-configuration annotation limit.
kubectl apply --server-side --force-conflicts \
  -f https://github.com/kyverno/kyverno/releases/download/v1.13.4/install.yaml
kubectl -n kyverno rollout status deploy/kyverno-admission-controller --timeout=180s

echo ">> installing the LitmusChaos ChaosEngine CRD (gate target only; no operator)"
# Just the CRD, pinned: Kyverno rejects a policy naming a kind that does not
# resolve. Installed in the BASE path because the experimenter RBAC below
# grants litmuschaos.io writes — the admission gate must exist first.
kubectl apply --server-side --force-conflicts \
  -f https://raw.githubusercontent.com/litmuschaos/chaos-operator/3.19.0/deploy/crds/chaosengine_crd.yaml

echo ">> applying the Litmus admission gate BEFORE the RBAC grant (order matters)"
apply_policy_with_retry "${ROOT}/config/policies/kyverno/chaos/require-chaos-namespace-litmus.yaml"
# The same limits, enforced by the API server itself: they hold when Kyverno
# does not.
kubectl_with_retry apply -f "${ROOT}/config/policies/native/guardrails.yaml"

echo ">> applying chaosagent RBAC + base policy bundle"
kubectl apply -f "${ROOT}/config/rbac/00-namespace-and-serviceaccounts.yaml"
kubectl apply -f "${ROOT}/config/rbac/01-observer-clusterrole.yaml"
kubectl apply -f "${ROOT}/config/rbac/02-experimenter-role.yaml"
# The in-cluster agent's bridge between the tiers: agent-observer may act as
# agent-experimenter and as nobody else (only `chaosagent serve` in a pod uses it).
kubectl apply -f "${ROOT}/config/rbac/03-agent-runtime.yaml"
# Built-in-kind policies apply now; chaos-CR policies need Chaos Mesh CRDs first
# (applied in the --with-rig branch below).
apply_policy_with_retry "${ROOT}/config/policies/kyverno/cap-replica-change.yaml"
# The HPA bounds cap ships BEFORE the experimenter's autoscaling grant above is
# usable in anger (gate before grant; test_manifests.py enforces the pairing).
apply_policy_with_retry "${ROOT}/config/policies/kyverno/cap-hpa-bounds.yaml"

if [[ "${WITH_RIG}" == "1" ]]; then
  echo ">> installing kube-prometheus-stack"
  helm repo add prometheus-community https://prometheus-community.github.io/helm-charts >/dev/null 2>&1 || true
  helm repo update >/dev/null
  # The remote-write receiver is what lets k6 push its request timings into
  # Prometheus: without it a load test still sees scaling, but cannot read
  # latency or error-rate SLOs.
  helm upgrade --install kps prometheus-community/kube-prometheus-stack \
    -n monitoring --create-namespace \
    --set prometheus.prometheusSpec.enableRemoteWriteReceiver=true \
    --wait --timeout 10m

  echo ">> installing metrics-server (HorizontalPodAutoscalers read CPU from it)"
  # kind's kubelets serve self-signed certificates, hence --kubelet-insecure-tls.
  helm repo add metrics-server https://kubernetes-sigs.github.io/metrics-server/ >/dev/null 2>&1 || true
  helm repo update >/dev/null
  helm upgrade --install metrics-server metrics-server/metrics-server \
    -n kube-system --set 'args={--kubelet-insecure-tls}' --wait --timeout 5m

  echo ">> installing Chaos Mesh"
  helm repo add chaos-mesh https://charts.chaos-mesh.org >/dev/null 2>&1 || true
  helm repo update >/dev/null
  helm upgrade --install chaos-mesh chaos-mesh/chaos-mesh \
    -n chaos-mesh --create-namespace \
    --set chaosDaemon.runtime=containerd \
    --set chaosDaemon.socketPath=/run/containerd/containerd.sock \
    --set dnsServer.create=true \
    --wait --timeout 10m

  echo ">> applying chaos-CR Kyverno policies (Chaos Mesh + Litmus CRDs now exist)"
  # One file at a time through the retry helper: a Kyverno webhook restart
  # mid-apply (e.g. under memory pressure) must not abort the whole bring-up.
  for policy in "${ROOT}"/config/policies/kyverno/chaos/*.yaml; do
    apply_policy_with_retry "${policy}"
  done

  echo ">> installing k6-operator (load during faults)"
  helm repo add grafana https://grafana.github.io/helm-charts >/dev/null 2>&1 || true
  helm repo update >/dev/null
  helm upgrade --install k6-operator grafana/k6-operator \
    -n k6-operator --create-namespace --wait --timeout 5m

  echo ">> applying k6 load Kyverno policies (k6 CRDs now exist)"
  for policy in "${ROOT}"/config/policies/kyverno/load/*.yaml; do
    apply_policy_with_retry "${policy}"
  done

  echo ">> installing the k6 scenario script every load test runs"
  # Installed by the operator, never by the agent: the experimenter role holds
  # no ConfigMap write grant, and `chaosagent loadtest` refuses to start if the
  # installed script differs from the one its own version ships.
  kubectl apply -f "${ROOT}/config/load/k6-scenario-configmap.yaml"

  echo ">> installing OpenCost (Phase 3 cost signal), wired to the kps Prometheus"
  helm repo add opencost https://opencost.github.io/opencost-helm-chart >/dev/null 2>&1 || true
  helm repo update >/dev/null
  helm upgrade --install opencost opencost/opencost \
    -n opencost --create-namespace \
    --set opencost.prometheus.internal.serviceName=kps-kube-prometheus-stack-prometheus \
    --set opencost.prometheus.internal.namespaceName=monitoring \
    --set opencost.prometheus.internal.port=9090 \
    --set opencost.metrics.serviceMonitor.enabled=true \
    --set opencost.metrics.serviceMonitor.additionalLabels.release=kps \
    --wait --timeout 5m
  # The ServiceMonitor matters: OpenCost attributes pods to Deployments through
  # its OWN emitted metrics (deployment_match_labels), so unless Prometheus
  # scrapes OpenCost every Deployment lands in __unallocated__ and the cost
  # signal is empty. Verified live 2026-09-02.

  echo ">> deploying Online Boutique into 'boutique'"
  kubectl apply -n boutique -f \
    https://raw.githubusercontent.com/GoogleCloudPlatform/microservices-demo/main/release/kubernetes-manifests.yaml

  # Stock cartservice OOMKills at its 128Mi limit and trips its 1s gRPC probe
  # timeout on kind. The resulting KubePodCrashLooping alert keeps the
  # incident-freeze probe (which queries ALERTS by namespace) refusing every
  # run in boutique. Fix the demo app, never the guardrail. Replicas are
  # untouched, so cap-replica-change admits the patch — through the Kyverno
  # webhook, hence the retry.
  echo ">> patching cartservice so it runs cleanly on kind (memory + probe timeouts)"
  kubectl_with_retry -n boutique patch deploy/cartservice --type=strategic -p '{
    "spec":{"template":{"spec":{"containers":[{"name":"server",
      "resources":{"limits":{"memory":"256Mi"}},
      "readinessProbe":{"timeoutSeconds":5},
      "livenessProbe":{"timeoutSeconds":5}}]}}}}'
fi

echo ">> rig is up. verify with: scripts/verify-guardrails.sh"
