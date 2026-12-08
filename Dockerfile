# The in-cluster agent: `chaosagent serve`.
#
#   docker build -t chaosagent:0.1.0 .
#
# Behind a TLS-intercepting proxy, hand pip the proxy's CA as a build secret:
#
#   docker build --secret id=pip_ca,src=/path/to/ca-bundle.crt -t chaosagent:0.1.0 .
#
# The image holds the Kubernetes client but not the LLM planner (the `cluster`
# extra, not `agent`): an installed agent runs typed specs and carries no model
# credentials.
FROM python:3.12-slim AS build

ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /src
COPY pyproject.toml README.md ./
COPY config/policies/engine.yaml config/policies/engine.yaml
COPY src ./src
RUN --mount=type=secret,id=pip_ca,required=false \
    python -m venv /opt/chaosagent \
    && if [ -s /run/secrets/pip_ca ]; then export PIP_CERT=/run/secrets/pip_ca; fi \
    && /opt/chaosagent/bin/pip install ".[cluster]"

FROM python:3.12-slim

# A fixed, unprivileged uid: the Deployment sets runAsNonRoot and a read-only
# root filesystem, and writes only to its data volume.
RUN useradd --uid 65532 --user-group --create-home --home-dir /home/chaosagent chaosagent \
    && install -d -o 65532 -g 65532 /var/lib/chaosagent
COPY --from=build /opt/chaosagent /opt/chaosagent
ENV PATH=/opt/chaosagent/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/home/chaosagent \
    CHAOSAGENT_DATA_DIR=/var/lib/chaosagent
USER 65532:65532
EXPOSE 8080
ENTRYPOINT ["chaosagent"]
CMD ["serve"]
