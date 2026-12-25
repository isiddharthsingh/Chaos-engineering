#!/usr/bin/env bash
# Install chaosd on a VM so chaosagent can inject faults into it. Run as root ON
# the machine — by hand, or from cloud-init / EC2 user data / Azure custom data
# / a GCE startup script. Works the same on AWS, Azure, GCP and on-prem.
#
# chaosd is Chaos Mesh's agent for machines. It serves an mTLS-only API that
# the Chaos Mesh controller calls to inject a fault and to undo it; nothing
# else can reach it without a certificate signed by the cluster's chaosd CA.
# Installing it is the machine's opt-in: no chaosd, no faults.
#
# Usage:
#   install-chaosd.sh --certs DIR [--version v1.7.1] [--https-port 31768] [--foreground]
#
#   --certs DIR    holds ca.crt, chaosd.crt and chaosd.key — the files
#                  scripts/add-vm.sh writes for this machine.
#   --foreground   run chaosd in the foreground instead of installing a systemd
#                  unit (containers, or a supervisor of your own).
set -euo pipefail

VERSION="v1.7.1"
HTTPS_PORT=31768
HTTP_PORT=31767
CERTS=""
FOREGROUND=0
PREFIX=/opt/chaosd
CONF=/etc/chaosd

die() { echo "error: $*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --certs) CERTS="${2:?}"; shift 2 ;;
    --version) VERSION="${2:?}"; shift 2 ;;
    --https-port) HTTPS_PORT="${2:?}"; shift 2 ;;
    --foreground) FOREGROUND=1; shift ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

[[ "$(id -u)" == "0" ]] || die "run as root: chaosd shapes traffic (tc, iptables) and signals processes"
[[ -n "${CERTS}" ]] || die "--certs is required: chaosd serves mTLS only (see scripts/add-vm.sh)"
for file in ca.crt chaosd.crt chaosd.key; do
  [[ -s "${CERTS}/${file}" ]] || die "${CERTS}/${file} is missing"
done

case "$(uname -m)" in
  x86_64|amd64) ARCH=amd64 ;;
  aarch64|arm64) ARCH=arm64 ;;
  *) die "unsupported architecture $(uname -m); chaosd ships amd64 and arm64" ;;
esac

echo ">> installing the tools chaosd drives (stress-ng, tc, ipset, iptables)"
if command -v apt-get >/dev/null; then
  DEBIAN_FRONTEND=noninteractive apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
    ca-certificates curl stress-ng iproute2 ipset iptables >/dev/null
elif command -v dnf >/dev/null; then
  dnf install -y -q ca-certificates curl stress-ng iproute-tc ipset iptables
elif command -v yum >/dev/null; then
  yum install -y -q ca-certificates curl stress-ng iproute-tc ipset iptables
else
  die "no apt-get, dnf or yum: install stress-ng, tc (iproute2), ipset and iptables yourself"
fi
# Network faults need the netem qdisc; most cloud kernels ship it as a module.
modprobe sch_netem 2>/dev/null || true

echo ">> installing chaosd ${VERSION} (${ARCH}) into ${PREFIX}"
TARBALL="chaosd-${VERSION}-linux-${ARCH}.tar.gz"
WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT
curl -fsSL -o "${WORK}/${TARBALL}" "https://mirrors.chaos-mesh.org/${TARBALL}"
tar -xzf "${WORK}/${TARBALL}" -C "${WORK}"
if [[ "${FOREGROUND}" == "0" ]]; then
  # A re-run (a new version, a renewed certificate) replaces a running chaosd.
  systemctl stop chaosd 2>/dev/null || true
fi
mkdir -p "${PREFIX}"
# chaosd keeps its tools/ beside the binary, and its record of the faults it
# applied in chaosd.dat. Keep that record: a fault chaosd has forgotten cannot
# be undone.
find "${PREFIX}" -mindepth 1 -maxdepth 1 ! -name 'chaosd.dat*' -exec rm -rf {} +
cp -R "${WORK}/chaosd-${VERSION}-linux-${ARCH}/." "${PREFIX}/"
ln -sf "${PREFIX}/chaosd" /usr/local/bin/chaosd

echo ">> installing the certificates into ${CONF}"
mkdir -p "${CONF}"
install -m 0644 "${CERTS}/ca.crt" "${CONF}/ca.crt"
install -m 0644 "${CERTS}/chaosd.crt" "${CONF}/chaosd.crt"
install -m 0600 "${CERTS}/chaosd.key" "${CONF}/chaosd.key"

# mTLS only. chaosd always opens a plain-HTTP port beside the HTTPS one, and
# --host binds both, so binding to loopback would hide the HTTPS port too. With
# --CA and --cert set, as here, that port answers only health and version;
# without them it serves the whole fault API, as root, to anyone. Nothing here
# uses it, so drop it on every interface, loopback included, as a second layer
# behind the certificates. The rule is re-applied before every start because
# iptables rules do not survive a reboot.
cat >"${PREFIX}/guard-http.sh" <<GUARD
#!/bin/sh
# Drop chaosd's plain-HTTP port (${HTTP_PORT}), from this machine too. If this
# fails, chaosd does not start: a machine without the rule is not set up right.
set -e
guard() {
  "\$1" -C INPUT -p tcp --dport ${HTTP_PORT} -j DROP 2>/dev/null \\
    || "\$1" -I INPUT -p tcp --dport ${HTTP_PORT} -j DROP
}
guard iptables
# A kernel booted without IPv6 has nothing to guard, and ip6tables fails on it.
if [ -e /proc/net/if_inet6 ]; then guard ip6tables; fi
GUARD
chmod 0755 "${PREFIX}/guard-http.sh"

SERVE=("${PREFIX}/chaosd" server
  --port "${HTTP_PORT}"
  --https-port "${HTTPS_PORT}"
  --enable-pprof=false
  --CA "${CONF}/ca.crt" --cert "${CONF}/chaosd.crt" --key "${CONF}/chaosd.key")

if [[ "${FOREGROUND}" == "1" ]]; then
  "${PREFIX}/guard-http.sh"
  echo ">> starting chaosd in the foreground (mTLS on :${HTTPS_PORT})"
  exec "${SERVE[@]}"
fi

echo ">> installing and starting the chaosd systemd unit"
cat >/etc/systemd/system/chaosd.service <<EOF
[Unit]
Description=chaosd (Chaos Mesh fault agent, driven by chaosagent)
After=network-online.target
Wants=network-online.target

[Service]
ExecStartPre=${PREFIX}/guard-http.sh
ExecStart=${SERVE[*]}
WorkingDirectory=${PREFIX}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable chaosd
systemctl restart chaosd
echo ">> chaosd is serving mTLS on :${HTTPS_PORT}. Allow that port from the cluster's"
echo "   nodes only (security group / NSG / firewall rule), and nothing else."
