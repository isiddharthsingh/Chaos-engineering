# The in-cluster agent

`chaosagent serve` is the agent installed in a cluster. It accepts tests over
an authenticated HTTP API and runs them one at a time through the same
lifecycles as the command line: chaos experiments, load tests and bounded
replica changes. You install it once per cluster, then send it specs from a
laptop or a pipeline.

```
 laptop / CI                         the cluster
 ───────────                         ─────────────────────────────────────────
 chaosagent agent submit  ──HTTP──▶  chaosagent pod (ServiceAccount agent-observer)
   --spec loadtest.json                 │ impersonates agent-experimenter for writes
                                        ├─▶ policy engine → dry-run → apply
                                        ├─▶ Chaos Mesh / k6 operator / scale
                                        └─▶ Prometheus (steady state, SLO, replicas)
```

The image carries no model credentials and no LLM planner: an installed agent
only runs typed specs. Planning from plain English happens on the client
(`chaosagent agent plan`), and what it produces is a spec like any other.

## Install

Prerequisites, installed separately: Kubernetes 1.30 or newer, **Kyverno** (the
admission gates — the chart refuses to install its write grants without it),
**Chaos Mesh** (faults), the **k6 operator** (load), and a **Prometheus** that
scrapes kube-state-metrics. Run at least three Kyverno admission pods: while
none is running, faults are refused and so are the cluster's HPA updates.

```bash
# 1. Build the image and push it somewhere the cluster can pull from.
docker build -t registry.example.com/chaosagent:0.1.0 .
docker push registry.example.com/chaosagent:0.1.0

# 2. Install. The namespace is fixed: the admission policies name its ServiceAccounts.
helm install chaosagent deploy/helm/chaosagent \
  --namespace chaos-agent-system --create-namespace \
  --set image.repository=registry.example.com/chaosagent \
  --set target.id=staging-eu --set target.environment=staging \
  --set 'namespaces={shop,checkout}' \
  --set prometheus.url=http://prometheus.monitoring.svc:9090 \
  --set prometheus.remoteWriteUrl=http://prometheus.monitoring.svc:9090/api/v1/write

# 3. Opt each namespace in. The chart never labels a namespace for you.
kubectl label namespace shop chaos-enabled=true
kubectl label namespace checkout chaos-enabled=true
```

If `scripts/install-cluster.sh` prepared the cluster, add
`--take-ownership --force-conflicts` to the install (Helm 3.17+:
`--take-ownership` only). The script already applied the policies and RBAC the
chart contains, and Helm refuses to install over objects it does not own.

| Value | Meaning |
|---|---|
| `target.environment` | **Required**: `dev`, `staging` or `prod`. There is no default. On `prod` the policy engine refuses every chaos and load action. |
| `namespaces` | **Required**: where the agent may act. Each gets the experimenter Role and the k6 scenario script. |
| `target.id` | How specs name this cluster (`target_id`). Specs sent to the agent may leave it out. |
| `prometheus.url` | Where the agent reads steady state, SLOs and replica counts. |
| `prometheus.remoteWriteUrl` | Where k6 pushes its timings. Empty: load tests run but latency and error-rate SLOs cannot be read. |
| `k6.image` | Runner image, for mirrored or air-gapped registries. |
| `auth.existingSecret` | A Secret with the API token under key `token`. Empty: the chart generates one and keeps it across upgrades. |
| `persistence.enabled` | Keep run records on a PVC. Off: they live in an `emptyDir` and are lost when the pod is replaced. |
| `machines.namespaces` | Namespaces of chaosd VMs (`PhysicalMachine` objects) the agent also serves, as a VM group. Each gets the experimenter Role; the chart adds the cluster-wide `use` grant Chaos Mesh requires. A namespace holds workloads or machines, never both. See [`multi-cloud-and-vms.md`](multi-cloud-and-vms.md). |
| `machines.targetId`, `machines.provider` | How specs name the VM group (default `vms`), and where the machines run (`aws`, `azure`, `gcp`, `onprem`). |

What the chart installs: the two ServiceAccounts, the read-only ClusterRole,
the experimenter Role in each namespace, the ten Kyverno policies, the
same core limits as built-in admission policies (these hold when Kyverno does
not), the k6
scenario ConfigMap in each namespace, the token Secret, and one Deployment
(one replica, non-root, read-only root filesystem, all capabilities dropped)
behind a ClusterIP Service.

## Use

```bash
kubectl -n chaos-agent-system port-forward svc/chaosagent 8080:8080 &
export CHAOSAGENT_AGENT_URL=http://127.0.0.1:8080
export CHAOSAGENT_API_TOKEN=$(kubectl -n chaos-agent-system get secret chaosagent-api-token \
    -o jsonpath='{.data.token}' | base64 -d)

chaosagent agent info                                   # what it serves and may touch
chaosagent agent submit --spec examples/loadtest-frontend.json --dry-run
chaosagent agent submit --spec examples/loadtest-frontend.json --output report.json
chaosagent agent runs                                   # recent runs
chaosagent agent show <run-id>                          # one report
chaosagent agent abort <run-id>                         # stop it and tear down
```

`agent submit` waits, prints the same report as the local command, and exits
with the same code (`0` ok · `2` refused by policy · `3` stopped on a breach ·
`1` error), so a pipeline can gate on it. The kind of test is inferred from the
spec; `--kind` overrides. `--token-file` reads the token from a file; it is
never accepted as a flag value.

To have the planner write the spec (needs the `agent` extra on the client, and
read access to the cluster for its tools):

```bash
chaosagent agent plan --kind loadtest --namespace shop \
    --intent "how many users can checkout hold before it has to scale" \
    --output planned.json
chaosagent agent submit --spec planned.json
```

### HTTP API

Every `/api/v1` route needs `Authorization: Bearer <token>`.

| Route | |
|---|---|
| `GET /healthz`, `GET /readyz` | Liveness and readiness. No auth. |
| `GET /api/v1/info` | The target, its namespaces, the VM group it serves (if any), the kinds of run, the policy caps runs are judged by, queue counts. |
| `POST /api/v1/runs` | `{"kind": "loadtest", "spec": {...}, "dry_run": false}` → `202` with the run. `400` names what is wrong with the spec; `429` when the queue is full; `503` when the agent cannot write its run journal. |
| `GET /api/v1/runs[?limit=N]` | Recent runs, newest first. |
| `GET /api/v1/runs/{id}` | One run with its report. |
| `GET /api/v1/runs/{id}/report` | The report as text (`409` until the run has finished). |
| `POST /api/v1/runs/{id}/abort` | Stop it and remove what it applied. |

Runs are executed one at a time, in order. Up to 20 may wait in the queue.

`agent submit` rides out a few failed status polls in a row (a port-forward
that resets, a 502 from an ingress) before it gives up; the run itself carries
on in the agent either way. `agent plan` designs inside the caps the agent
reports, not the defaults of the machine it runs on.

## What it is allowed to do

- The pod runs as `agent-observer`: read-only across the cluster.
- For a write it impersonates `agent-experimenter`, whose Role exists only in
  the namespaces you listed. The pod's own right to impersonate is pinned to
  that one ServiceAccount (`config/rbac/03-agent-runtime.yaml`).
- Every write passes the policy engine and a server-side dry-run first, and
  the Kyverno policies enforce the same caps at admission even if the agent is
  bypassed.
- The API refuses to start on a non-loopback address without a token.
  Anyone holding the token can start faults and load in the listed namespaces
  — treat it like a deploy credential. For traffic beyond a port-forward, give
  it TLS (`--tls-cert`/`--tls-key`) or put it behind your ingress.

## When things stop

| Event | What happens |
|---|---|
| `agent abort` | The run's fault, load or unverified replica change is removed, then the run is recorded as `aborted`. If the removal itself failed, the record says so (`its teardown was not confirmed: …`) instead of claiming a clean stop. |
| Pod deleted, node drained, `helm upgrade` | On `SIGTERM` the agent tears down the running test before it exits (up to 45 s; the pod's grace period is 60 s). That run, and anything still queued, is recorded as `aborted`. |
| Pod killed outright (OOM, node loss) | Faults and load are self-bounding and end on their own. On restart the agent removes anything it left in its namespaces and records the run as `interrupted`; nothing is resumed. If a namespace could not be swept, the record of a run interrupted there says its leftovers may still be present. |

A replica change that was applied but not yet verified when the pod was killed
is not rolled back by the restart — a replica count carries no label to find
it by. The interrupted run's record says so, and to check the workload's count.

With `--tls-cert`/`--tls-key` the handshake runs on each connection's own
thread under a 30 s timeout, so a client that connects and says nothing cannot
hold up the API or the kubelet's probes.

## Troubleshooting

**`401` from every command** — the token is missing or wrong. Re-read it from
the Secret; `CHAOSAGENT_API_TOKEN` or `--token-file`.

**A load test fails with "the k6 scenario script is not installed"** — the
namespace is not in the chart's `namespaces`, or the ConfigMap was removed.
`helm upgrade` with the namespace listed, or
`chaosagent loadtest-script --namespace <ns> | kubectl apply -f -`.

**"load ... never took effect"** — the k6 runner image could not be pulled or
the runner never started. Set `k6.image` to an image your nodes can pull.

**"fault was admitted but never took effect"** — Chaos Mesh accepted the fault
but could not inject it. Network faults need the `sch_netem` kernel module on
the node; some sandboxes and minimal node images lack it. The report says
"resilience: not measured" rather than scoring a fault that never happened.

**New runs are refused by `single-experiment` after such a failure** — a Chaos
Mesh object that could not inject can also fail to clean up, and stays behind
on its finalizer. Remove it by hand:

```bash
kubectl -n <ns> get networkchaos,podnetworkchaos
kubectl -n <ns> patch networkchaos <name> --type merge -p '{"metadata":{"finalizers":[]}}'
kubectl -n <ns> delete podnetworkchaos --all
```

**Runs disappeared after an upgrade** — records live in an `emptyDir` unless
`persistence.enabled=true`.
