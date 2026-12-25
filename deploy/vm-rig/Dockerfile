# A stand-in "VM" for the local rig: a plain Ubuntu machine that runs
# node_exporter (so Prometheus can see it) and, once scripts/vm-rig-up.sh hands
# it certificates, chaosd installed by the very script real VMs use
# (scripts/install-chaosd.sh). Not for production — real VMs run the script
# directly.
FROM ubuntu:24.04

ARG TARGETARCH
ARG NODE_EXPORTER_VERSION=1.9.1

RUN apt-get update -qq \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
      ca-certificates curl procps tar \
 && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL -o /tmp/ne.tgz \
      "https://github.com/prometheus/node_exporter/releases/download/v${NODE_EXPORTER_VERSION}/node_exporter-${NODE_EXPORTER_VERSION}.linux-${TARGETARCH}.tar.gz" \
 && tar -xzf /tmp/ne.tgz -C /tmp \
 && install -m 0755 "/tmp/node_exporter-${NODE_EXPORTER_VERSION}.linux-${TARGETARCH}/node_exporter" /usr/local/bin/node_exporter \
 && rm -rf /tmp/ne.tgz /tmp/node_exporter-*

COPY install-chaosd.sh /usr/local/bin/install-chaosd.sh

# node_exporter under a crude supervisor: like systemd's Restart=, it brings a
# killed exporter back — after 15s, long enough for a scrape to notice.
CMD ["/bin/bash", "-c", "while true; do node_exporter --web.listen-address=:9100; sleep 15; done"]
