#!/usr/bin/env bash
# A local VM group for trying VM faults without a cloud account: Ubuntu
# containers on the kind network stand in for VMs. Each one gets chaosd through
# the same two steps a real VM does (scripts/add-vm.sh, then
# scripts/install-chaosd.sh) and is registered as a PhysicalMachine in the
# 'vms' namespace. A Prometheus container scrapes their node_exporters, with
# every series labelled namespace="vms".
#
# Needs a kind cluster with Chaos Mesh and the chaosagent bundle, e.g.
#   scripts/install-cluster.sh --context kind-chaosagent --provider kind --vm-namespace vms
#
# Usage: scripts/vm-rig-up.sh [COUNT]   (default 2 machines; 50% of 2 is 1)
# Then:  chaosagent register examples/target-local-vms.json
#        chaosagent run --target local-vms --spec examples/experiment-vm-cpu.json \
#            --prom-url http://localhost:9091
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CLUSTER="${CHAOSAGENT_CLUSTER:-chaosagent}"
CONTEXT="kind-${CLUSTER}"
COUNT="${1:-2}"
NAMESPACE=vms
IMAGE=chaosagent-vm:local
NETWORK=kind
PROM_PORT="${CHAOSAGENT_VM_PROM_PORT:-9091}"
CERTS="${ROOT}/.vm-rig/certs"

[[ "${COUNT}" =~ ^[1-9][0-9]?$ ]] || { echo "error: COUNT must be 1-99" >&2; exit 1; }
kubectl --context "${CONTEXT}" get crd physicalmachines.chaos-mesh.org >/dev/null \
  || { echo "error: no Chaos Mesh in ${CONTEXT}; run scripts/install-cluster.sh first" >&2; exit 1; }

echo ">> building the stand-in VM image"
# A context of just the Dockerfile and the install script real VMs run.
build_context="$(mktemp -d)"
cp "${ROOT}/deploy/vm-rig/Dockerfile" "${ROOT}/scripts/install-chaosd.sh" "${build_context}/"
docker build -q -t "${IMAGE}" "${build_context}" >/dev/null
rm -rf "${build_context}"

targets=()
for i in $(seq 1 "${COUNT}"); do
  name="vm-${i}"
  echo ">> starting ${name}"
  docker rm -f "${name}" >/dev/null 2>&1 || true
  # NET_ADMIN: chaosd shapes traffic with tc/iptables, as root does on a VM.
  docker run -d --name "${name}" --hostname "${name}" --network "${NETWORK}" \
    --cap-add NET_ADMIN --label chaosagent.vm-rig=true "${IMAGE}" >/dev/null
  address="$(docker inspect -f "{{(index .NetworkSettings.Networks \"${NETWORK}\").IPAddress}}" "${name}")"
  "${ROOT}/scripts/add-vm.sh" --context "${CONTEXT}" --namespace "${NAMESPACE}" \
    --name "${name}" --address "${address}" --label app=checkout --out "${CERTS}/${name}"
  docker cp "${CERTS}/${name}" "${name}:/certs"
  docker exec -d "${name}" bash -c \
    "/usr/local/bin/install-chaosd.sh --certs /certs --foreground >/var/log/chaosd.log 2>&1"
  # Scrape by IPv4 address: chaosd's network faults filter IPv4 only, and on
  # the dual-stack kind network a scrape by name would go over IPv6 and slip
  # past a partition or a delay.
  targets+=("      - targets: ['${address}:9100']
        labels: {namespace: ${NAMESPACE}, instance: ${name}}")
done

echo ">> starting Prometheus for the machines on localhost:${PROM_PORT}"
mkdir -p "${ROOT}/.vm-rig"
cat >"${ROOT}/.vm-rig/prometheus.yml" <<YAML
global:
  scrape_interval: 5s
  evaluation_interval: 5s
scrape_configs:
  - job_name: vms
    static_configs:
$(printf '%s\n' "${targets[@]}")
YAML
docker rm -f vm-rig-prometheus >/dev/null 2>&1 || true
docker run -d --name vm-rig-prometheus --network "${NETWORK}" -p "127.0.0.1:${PROM_PORT}:9090" \
  --label chaosagent.vm-rig=true \
  -v "${ROOT}/.vm-rig/prometheus.yml:/etc/prometheus/prometheus.yml:ro" \
  prom/prometheus:v3.5.0 >/dev/null

echo ">> waiting for chaosd on every machine (it installs its tools first)"
for i in $(seq 1 "${COUNT}"); do
  for _ in $(seq 1 60); do
    if docker exec "vm-${i}" bash -c 'pgrep -x chaosd >/dev/null'; then break; fi
    sleep 5
  done
  docker exec "vm-${i}" bash -c 'pgrep -x chaosd >/dev/null' \
    || { echo "error: chaosd did not start on vm-${i}:"; docker exec "vm-${i}" tail -20 /var/log/chaosd.log; exit 1; }
done
kubectl --context "${CONTEXT}" -n "${NAMESPACE}" get physicalmachines
echo ">> VM rig is up: ${COUNT} machine(s), Prometheus on http://localhost:${PROM_PORT}"
