# chaosagent

AI agents that plan, run, and verify **chaos-engineering experiments**, **stress/load
tests**, and **capacity-planning actions** against infrastructure targets
(Kubernetes clusters, cloud accounts, VMs) — fully autonomously on dev/staging,
and **safely**.

The platform does **not** reinvent fault injection. It parameterizes proven,
self-reverting engines (Chaos Mesh, LitmusChaos, k6) and adds the missing layer:
**LLM-planned experiments with steady-state hypothesis verification and
deterministic auto-abort.** The agent's judgement is the *innermost* safety
layer, never the only one.

It runs two ways: as a command line against a cluster you can reach, or as a
small **agent installed in the cluster** that you send tests to. Either way you
can ask it a question such as *"how many users can this service hold before it
has to scale?"* and get the number back:

```
answer     : 4 users ran on 1 replica before any scaling; the workload scaled up
             at about 8 users (1 -> 2 replicas); with autoscaling it held 24 users.
```

## Defense in depth

Because dev/staging runs have **no human approval gate**, safety is enforced by
outward, machine-speed boundaries — all of which exist before the first
autonomous run:

```
 deterministic self-reverting fault engines
   -> policy-engine pre-flight check      (src/chaosagent/policy)
     -> RBAC / IAM least privilege         (config/rbac)
       -> environment scoping              dev/staging only; prod excluded by credential
         -> observability auto-abort       (src/chaosagent/observe)
           -> LLM judgement                (src/chaosagent/agents)   <- innermost
```

Any single layer failing still bounds the blast radius. **prod is unreachable by
an autonomous credential** — not a prompt rule, a credential boundary.

## Layout

| Path | What |
|---|---|
| `src/chaosagent/domain` | Typed models: targets, actions, policy decisions |
| `src/chaosagent/registry` | Target inventory (env tiers, scope labels, credential refs) |
| `src/chaosagent/policy` | Deterministic pre-flight policy engine (the "second signer") |
| `src/chaosagent/agents` | MCP wiring, permission gate + action binding, observer harness, and the planner that turns plain English into an experiment, load-test or capacity spec |
| `src/chaosagent/faults` | FaultSpec -> Chaos Mesh CR composers; `compose_cr` dispatches every fault family (Kyverno-compatible by construction) |
| `src/chaosagent/load` | LoadSpec -> k6 `TestRun` composer (load applied during a fault) |
| `src/chaosagent/observe` | Prometheus client, steady-state hypotheses, observe loop (auto-abort) |
| `src/chaosagent/execute` | Gate-checked executor (server-side dry-run, ungated abort delete) |
| `src/chaosagent/experiment` | Experiment spec, lifecycle state machine, `run` runner, GameDay `suite` runner |
| `src/chaosagent/analyze` | Probe-based resilience score (pinned default rubric) + deterministic fix suggestions |
| `src/chaosagent/capacity` | Capacity spec, deterministic recommender + signals (utilization, OpenCost, VPA), auto-reverting scale lifecycle, `recommend`/`scale` runners |
| `src/chaosagent/loadtest` | Load-test spec, the fixed k6 scenario script, the ramp lifecycle (watches users, replicas and SLO on every tick) and the capacity report |
| `src/chaosagent/server` | The in-cluster agent: run queue, HTTP API, `serve`, and the `agent` client commands |
| `config/policies` | `engine.yaml` (source of truth) + Kyverno admission bundle |
| `config/rbac` | Tiered ServiceAccounts + least-privilege Roles |
| `config/load` | The k6 scenario ConfigMap load tests run |
| `deploy/helm/chaosagent`, `Dockerfile` | The chart and image that install the agent in a cluster |
| `scripts` | Local kind rig bring-up / teardown |
| `examples` | Sample target, action, experiment, capacity and load-test specs |

## Quickstart

```bash
uv sync                     # core + dev deps
uv sync --extra agent       # add the Claude Agent SDK + k8s client (the "hands")

uv run pytest               # unit + safety-gate tests
uv run ruff check .         # lint
uv run mypy                 # types

# Register a target and run the pre-flight policy check on an action:
uv run chaosagent register examples/target-kind-local.json
uv run chaosagent list
uv run chaosagent check examples/action-denied-unlabelled-ns.json   # -> denied
uv run chaosagent check examples/action-allowed-poddelete.json      # -> allowed

# Run one autonomous experiment end to end on the local rig:
scripts/kind-up.sh --with-rig      # Kyverno + Chaos Mesh + Prometheus + Boutique
# The full rig needs ~4 GiB free in the Docker VM; on Docker Desktop give it 12+ GiB.
kubectl -n monitoring port-forward svc/kps-kube-prometheus-stack-prometheus 9090:9090 &
uv run chaosagent run --target kind-local \
    --spec examples/experiment-cartservice.json --dry-run   # pre-flight only
uv run chaosagent run --target kind-local \
    --spec examples/experiment-cartservice.json             # the full loop
# exit codes: 0 verified | 2 policy denied | 3 auto-aborted on SLO breach

# Capacity (Phase 3): recommend is read-only; scale keeps a verified change
# and deterministically auto-reverts on a settle-window breach.
kubectl -n opencost port-forward svc/opencost 9003:9003 &   # optional cost signal
uv run chaosagent recommend --target kind-local --namespace boutique \
    --workload deployment/cartservice --opencost-url http://localhost:9003
# Stock cartservice runs 1 replica, and no change from 1 fits the +/-50% cap,
# so set the starting point yourself. The cap binds the agent's identity only:
# you, your pipelines and the HorizontalPodAutoscaler are not constrained by it.
kubectl -n boutique scale deploy/cartservice --replicas=2
uv run chaosagent scale --target kind-local \
    --spec examples/capacity-cartservice.json               # 2 -> 3 (+50%)
# exit codes: 0 change kept | 2 policy denied | 3 auto-reverted | 1 error

# Load test: how many users before the frontend has to scale?
kubectl -n boutique autoscale deploy/frontend --cpu-percent=50 --min=1 --max=4
uv run chaosagent loadtest --target kind-local \
    --spec examples/loadtest-frontend.json \
    --k6-remote-write-url http://kps-kube-prometheus-stack-prometheus.monitoring.svc:9090/api/v1/write
# exit codes: 0 profile ran | 3 stopped at the breaking point | 2 policy denied | 1 error

# Or ask in plain English (needs the agent extra and a Claude Code login);
# the planner reads the cluster, writes the spec, and can change nothing:
uv run chaosagent loadtest --target kind-local --namespace boutique \
    --intent "how many users can the frontend hold before it has to scale"
uv run chaosagent plan --kind loadtest --target kind-local --namespace boutique \
    --intent "spike the frontend to 100 users" --output planned.json   # plan only
```

See [`docs/load-testing.md`](docs/load-testing.md) for the spec, the report and
what stops a test.

## Install the agent in a cluster

```bash
docker build -t <registry>/chaosagent:0.1.0 . && docker push <registry>/chaosagent:0.1.0
helm install chaosagent deploy/helm/chaosagent \
    --namespace chaos-agent-system --create-namespace \
    --set image.repository=<registry>/chaosagent \
    --set target.environment=staging --set 'namespaces={shop}' \
    --set prometheus.url=http://prometheus.monitoring.svc:9090 \
    --set prometheus.remoteWriteUrl=http://prometheus.monitoring.svc:9090/api/v1/write
kubectl label namespace shop chaos-enabled=true

kubectl -n chaos-agent-system port-forward svc/chaosagent 8080:8080 &
export CHAOSAGENT_AGENT_URL=http://127.0.0.1:8080
export CHAOSAGENT_API_TOKEN=$(kubectl -n chaos-agent-system get secret \
    chaosagent-api-token -o jsonpath='{.data.token}' | base64 -d)
chaosagent agent submit --spec my-loadtest.json      # same report, same exit codes
```

The agent needs Kyverno, Chaos Mesh, the k6 operator and Prometheus in the
cluster. [`docs/in-cluster-agent.md`](docs/in-cluster-agent.md) covers the
values, the API, what the agent may touch, and troubleshooting.

## Safety gate (release-gating test)

`tests/test_safety_gate.py` asserts the invariants that make "fully autonomous"
defensible, against the **shipped** policy config:

- a fault **cannot** execute outside a `chaos-enabled=true` namespace,
- a capacity action **cannot** exceed the replica cap (±50%),
- every admitted capacity change is **revertible under the same caps** that
  admitted it (`revert-admissible`), so the auto-revert can never be blocked
  by our own guardrails,
- **no** state-changing action can reach a prod target,
- the loop **auto-aborts** within one observe interval of a synthetic SLO breach,
  deleting the fault CR before any subsequent sleep,
- an **unbound write cannot reach the cluster** (zero API calls),
- the engine is **deterministic**.

## Status

- **Phase 0 — Foundations + guardrail spine — ✅ complete.** Registry, deterministic
  policy engine, Kyverno + RBAC bundle, read-only Claude Agent SDK harness.
- **Phase 1 — Autonomous chaos MVP on kind — ✅ complete.** One command drives
  intent/spec → pre-flight (engine + live Kyverno dry-run) → baseline → PodChaos
  inject → PromQL observe loop → deterministic auto-abort on SLO breach →
  rollback → resilience score + fixes. LLM-free `--spec` path included.
- **Phase 2 — Fault library + load + scoring — code complete; EKS parity pending.**
  `compose_cr` dispatches every fault family (pod / network / stress / io / dns /
  time) to a Kyverno-compatible composer; optional k6 `TestRun` load rides the
  fault's policy binding and is torn down with it; Litmus-style probe kinds feed
  a weighted scoring rubric whose default pins the Phase-1 formula; `chaosagent
  suite` runs GameDays sequentially (stops on abort or error by default); k6 and Litmus
  `ChaosEngine` each have their own `chaos-enabled` admission gate. Remaining:
  the cloud-parity run on EKS (`examples/target-eks-staging.json`, IRSA).
- **Phase 3 — Autonomous capacity planning — ✅ complete (live-verified on kind,
  2026-09-02).** The second action family through the same spine: `chaosagent
  recommend` (read-only, deterministic proportional sizing clamped to the caps,
  OpenCost cost delta and VPA targets as advisory signals) and `chaosagent
  scale` (PREFLIGHT engine + `/scale` server-side dry-run → baseline → apply →
  settle-window observe → keep on green / **auto-revert on the breaching
  tick**). A new engine rule (`revert-admissible`) refuses any change whose
  inverse would breach the replica cap, so every autonomous change is
  revertible by construction; the HPA bounds admission cap ships before the
  experimenter's HPA grant (gate before grant, pairing-tested). On the rig:
  `recommend` wrote nothing; `scale` 2→3 was kept with the steady state held
  through baseline and settle and exactly one deployment transition; an
  engineered post-change breach reverted 0.4 s after detection (exit 3); a 4→2
  downscale was denied at PREFLIGHT by `revert-admissible` (exit 2); a
  synthetic firing alert froze the run before any write (exit 2); the HPA
  bound cap admits a +50% maxReplicas change and denies +67%. The pass
  caught and fixed three latent defects: the `cap-hpa-bounds` Kyverno
  arithmetic failed on every HPA update (operands now coerced to numbers), the
  incident-freeze probe counted kube-prometheus's `InfoInhibitor` meta-alert
  as an incident (now excluded, with `severity=info`), and the Prometheus
  client reconnected on every observe tick (keep-alive now outlives the
  interval).
- **Load tests and the in-cluster agent — ✅ complete (live-verified on kind,
  2026-12-08).** The third action family through the same spine:
  `chaosagent loadtest` ramps simulated users at a workload through a fixed k6
  script and reports how many users ran before it scaled, where each scale-up
  happened, what it held with autoscaling and where it broke (`load-cap` engine
  rule with a Kyverno twin for runner pods). `chaosagent serve` packages every
  lifecycle as an agent installed by Helm: token-authenticated HTTP API, one
  run at a time, abort and `SIGTERM` tear down what is applied, a restart
  sweeps leftovers. The planner now designs load tests and replica changes as
  well as experiments (`--intent` on `run`/`loadtest`/`scale`, `plan`,
  `agent plan`). On the rig, through the installed agent: the frontend answer
  above; a pod kill scored 100/100; an out-of-scope namespace, a +200% scale
  and an 11-pod load test were all refused; deleting the agent's pod mid-test
  removed the load before the pod exited; a `SIGKILL` mid-test was swept on
  restart and recorded as interrupted. The pass also fixed runs that scored a
  fault which never injected (now "not measured", exit 1) and lifecycles that
  left a fault, load or unverified scale in place on Ctrl-C or `SIGTERM`.
- **Next:** Phase 2's cloud-parity run on EKS (needs a live staging cluster),
  then Phase 4: multi-cloud + VMs + Temporal durability + prod escalation +
  VPA/KEDA/Karpenter writes.

See [`docs/architecture.md`](docs/architecture.md) for the full design,
[`docs/load-testing.md`](docs/load-testing.md) and
[`docs/in-cluster-agent.md`](docs/in-cluster-agent.md) for the two guides, and
[`docs/roadmap.md`](docs/roadmap.md) for the phase build plans (components
mapped to files, verification, and definition of done).
