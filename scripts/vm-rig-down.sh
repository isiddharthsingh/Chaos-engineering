#!/usr/bin/env bash
# Tear down the local VM rig: the stand-in VMs, their Prometheus, their
# PhysicalMachine objects and the certificates written for them.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONTEXT="kind-${CHAOSAGENT_CLUSTER:-chaosagent}"
ids="$(docker ps -aq --filter label=chaosagent.vm-rig=true)"
[[ -z "${ids}" ]] || docker rm -f ${ids} >/dev/null
kubectl --context "${CONTEXT}" -n vms delete physicalmachines \
  -l app.kubernetes.io/part-of=chaosagent --ignore-not-found 2>/dev/null || true
rm -rf "${ROOT}/.vm-rig"
echo ">> VM rig removed"
