#!/usr/bin/env bash
# Register a VM with a VM group: sign its chaosd certificate with the cluster's
# chaosd CA and create its PhysicalMachine object. Run where kubectl reaches the
# cluster that holds the group (the target's kube_context).
#
# A machine is in a fault's blast radius only once it is registered here, in a
# namespace labelled chaos-enabled=true, and its labels match the fault's
# selector. The agent cannot register machines itself (it has no write on
# physicalmachines), so adding a VM is always an operator's decision.
#
# Usage:
#   scripts/add-vm.sh --namespace NS --name NAME --address HOST_OR_IP \
#       [--label key=value ...] [--context CTX] [--out DIR] [--csr FILE] [--port 31768]
#
#   --address   how the cluster reaches the VM's chaosd (private IPv4 address or
#               DNS name, no port: chaosd does not listen on IPv6).
#   --label     a PhysicalMachine label faults select on (e.g. app=checkout).
#   --out       where to write ca.crt, chaosd.crt (and chaosd.key) for the VM;
#               default ./chaosd-certs/NAME. Copy it to the VM and run
#               scripts/install-chaosd.sh --certs DIR there.
#   --csr       sign a CSR generated ON the VM instead, so its private key never
#               leaves it (openssl req -new -newkey rsa:2048 -nodes
#               -keyout chaosd.key -out chaosd.csr -subj /CN=chaosd.chaos-mesh.org).
set -euo pipefail

NAMESPACE=""
NAME=""
ADDRESS=""
CONTEXT=""
OUT=""
CSR=""
PORT=31768
LABELS=()
# The name the Chaos Mesh controller verifies on every chaosd certificate,
# whatever address it dials.
CHAOSD_DNS_NAME="chaosd.chaos-mesh.org"
CA_SECRET="chaos-mesh-chaosd-client-certs"
CA_NAMESPACE="${CHAOS_MESH_NAMESPACE:-chaos-mesh}"

die() { echo "error: $*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --namespace) NAMESPACE="${2:?}"; shift 2 ;;
    --name) NAME="${2:?}"; shift 2 ;;
    --address) ADDRESS="${2:?}"; shift 2 ;;
    --label) LABELS+=("${2:?}"); shift 2 ;;
    --context) CONTEXT="${2:?}"; shift 2 ;;
    --out) OUT="${2:?}"; shift 2 ;;
    --csr) CSR="${2:?}"; shift 2 ;;
    --port) PORT="${2:?}"; shift 2 ;;
    -h|--help) sed -n '2,23p' "$0"; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

dns_label='^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'
[[ "${NAMESPACE}" =~ ${dns_label} ]] || die "--namespace must be a DNS label"
[[ "${NAME}" =~ ${dns_label} ]] || die "--name must be a DNS label"
[[ "${ADDRESS}" =~ ^[A-Za-z0-9.-]+$ ]] \
  || die "--address must be a host name or IPv4 address, without a port (use --port)"
[[ "${PORT}" =~ ^[0-9]+$ ]] || die "--port must be a number"
for label in "${LABELS[@]+"${LABELS[@]}"}"; do
  [[ "${label}" =~ ^[A-Za-z0-9./_-]+=[A-Za-z0-9._-]*$ ]] || die "--label '${label}' must be key=value"
done
OUT="${OUT:-./chaosd-certs/${NAME}}"

k() { if [[ -n "${CONTEXT}" ]]; then kubectl --context "${CONTEXT}" "$@"; else kubectl "$@"; fi; }

enabled="$(k get namespace "${NAMESPACE}" -o jsonpath='{.metadata.labels.chaos-enabled}' 2>/dev/null)" \
  || die "namespace '${NAMESPACE}' does not exist (create and opt it in: scripts/install-cluster.sh --vm-namespace ${NAMESPACE})"
if [[ "${enabled}" != "true" ]]; then
  echo "warning: namespace '${NAMESPACE}' is not labelled chaos-enabled=true; faults there are refused until it is" >&2
fi

WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT
mkdir -p "${OUT}"

echo ">> reading the chaosd CA from ${CA_NAMESPACE}/${CA_SECRET}"
k -n "${CA_NAMESPACE}" get secret "${CA_SECRET}" -o jsonpath='{.data.ca\.crt}' | base64 -d >"${WORK}/ca.crt"
k -n "${CA_NAMESPACE}" get secret "${CA_SECRET}" -o jsonpath='{.data.ca\.key}' | base64 -d >"${WORK}/ca.key"
[[ -s "${WORK}/ca.crt" && -s "${WORK}/ca.key" ]] \
  || die "no chaosd CA in ${CA_NAMESPACE}/${CA_SECRET}: is Chaos Mesh installed with its default security mode?"

if [[ -n "${CSR}" ]]; then
  cp "${CSR}" "${WORK}/chaosd.csr"
else
  echo ">> generating the VM's key (pass --csr to keep it on the VM instead)"
  openssl req -new -newkey rsa:2048 -nodes -keyout "${OUT}/chaosd.key" \
    -out "${WORK}/chaosd.csr" -subj "/CN=${CHAOSD_DNS_NAME}" 2>/dev/null
  chmod 600 "${OUT}/chaosd.key"
fi

echo ">> signing the chaosd server certificate for ${NAME}"
cat >"${WORK}/ext.cnf" <<EOF
subjectAltName = DNS:${CHAOSD_DNS_NAME}
extendedKeyUsage = serverAuth
keyUsage = digitalSignature, keyEncipherment
EOF
openssl x509 -req -in "${WORK}/chaosd.csr" -CA "${WORK}/ca.crt" -CAkey "${WORK}/ca.key" \
  -CAcreateserial -out "${OUT}/chaosd.crt" -days 365 -sha256 \
  -extfile "${WORK}/ext.cnf" 2>/dev/null
cp "${WORK}/ca.crt" "${OUT}/ca.crt"

echo ">> registering PhysicalMachine ${NAMESPACE}/${NAME} -> https://${ADDRESS}:${PORT}"
{
  echo "apiVersion: chaos-mesh.org/v1alpha1"
  echo "kind: PhysicalMachine"
  echo "metadata:"
  echo "  name: ${NAME}"
  echo "  namespace: ${NAMESPACE}"
  echo "  labels:"
  echo "    app.kubernetes.io/part-of: chaosagent"
  for label in "${LABELS[@]+"${LABELS[@]}"}"; do
    echo "    ${label%%=*}: \"${label#*=}\""
  done
  echo "spec:"
  echo "  address: https://${ADDRESS}:${PORT}"
} | k apply -f -

cat <<EOF
>> ${NAME} registered. Certificates for the VM are in ${OUT}; on the VM run:
     sudo scripts/install-chaosd.sh --certs <that directory>
   and allow TCP ${PORT} to it from the cluster's nodes only.
EOF
