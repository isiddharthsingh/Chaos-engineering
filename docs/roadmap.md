# Roadmap — Phases 1–3, load tests, the in-cluster agent and Phase 4a (all complete), and what is next

The build plan for Phases 1–3, mapped to the existing code so a fresh session
can start immediately. Phase 0 (foundations + guardrail spine) is complete; see
[`architecture.md`](architecture.md) for the design and the
[README](../README.md) for status. Each phase has a build-ready spec:
[`phase-2-plan.md`](phase-2-plan.md), [`phase-3-plan.md`](phase-3-plan.md).

## What Phase 0 already gives you (reuse, don't rebuild)

| Capability | Module |
|---|---|
| Typed intent: `FaultSpec`, `ProposedAction`, `ReplicaChange`, `FaultType` (pod/network/cpu/mem/io/dns/time) | `src/chaosagent/domain/` |
| Deterministic pre-flight policy engine (9 rules) | `src/chaosagent/policy/engine.py` |
| Bind action → registered target (env/kind/scope, anti-spoof) | `src/chaosagent/resolve.py` |
| Target inventory (env tiers, namespace scope, credential refs) | `src/chaosagent/registry/` |
| Permission gate with an **`EXPERIMENT` mode stub** to wire | `src/chaosagent/agents/permission.py` |
| Read-only agent harness + MCP wiring (K8s / Prometheus / Grafana) | `src/chaosagent/agents/` |
| Kyverno admission bundle (chaos-namespace, replica-cap, blast-radius, TTL) + tiered RBAC | `config/policies/`, `config/rbac/` |
| Local rig + live guardrail checks | `scripts/kind-up.sh --with-rig`, `scripts/verify-guardrails.sh` |

**Invariant to preserve in every phase:** the LLM only emits typed intent
(`FaultSpec` / `ProposedAction`); everything destructive goes through
`resolve_action` → `PolicyEngine` → server-side dry-run → the executor. Never let
the model make a raw destructive call.

---

## Phase 1 — Autonomous chaos MVP (local kind cluster) — ✅ complete

**Goal:** the agent runs one experiment end-to-end with **no human in the loop**,
on the local rig, with the guardrail spine intact.

**Shipped as:** `chaosagent run --target <id> (--spec FILE | --intent "...")`.
Exit codes: 0 verified · 2 policy/pre-flight denied · 3 auto-aborted · 1 error.

### The loop (one run = one state machine)

```
intent → PLAN → pre-flight policy self-check (dry-run) → baseline steady-state check
      → INJECT pod-kill → OBSERVE loop (PromQL) → verify hypothesis / AUTO-ABORT on SLO breach
      → ROLLBACK (self-reverting) → REPORT (resilience score + fixes)
```

### Components to build

| # | Component | Where | Status |
|---|---|---|---|
| 1 | **Chaos Mesh CR composer** — `FaultSpec` → `PodChaos` CR (fault_type→action, ratio→`mode: fixed-percent`+`value`, selector→`labelSelectors`, duration→`spec.duration`) | `src/chaosagent/faults/chaosmesh.py` | ✅ Kyverno-compatible by construction (value ≤ 50, duration set, never `mode: all`); asserted across the policy-passable input space |
| 2 | **Prometheus client** — instant + range PromQL over the HTTP API (`httpx`, already a dep) | `src/chaosagent/observe/prometheus.py` | ✅ sync client, TDD via `httpx.MockTransport` |
| 3 | **Steady-state hypothesis** — `SteadyStateHypothesis(query, comparator, threshold)` with `.evaluate(client)` | `src/chaosagent/observe/hypothesis.py` | ✅ frozen pydantic; fail-closed `on_no_data`; no `==` comparator |
| 4 | **Executor** — apply/delete the CR via the kubernetes client as the **experimenter** SA (impersonation); only after policy-allow + dry-run pass | `src/chaosagent/execute/kubernetes.py` | ✅ gate binding wired; abort delete is never gated |
| 5 | **Observe loop + auto-abort** — poll Prometheus every N s during injection; on hypothesis breach, delete the CR **immediately** (deterministic, beneath the LLM) | `src/chaosagent/observe/loop.py` | ✅ returns on the breaching tick with no sleep after detection |
| 6 | **Lifecycle state machine** — PLAN→PREFLIGHT→BASELINE→INJECT→OBSERVE→VERIFY/ABORT→ROLLBACK→REPORT | `src/chaosagent/experiment/lifecycle.py` | ✅ sync, injectable `Clock`; Temporal deferred to Phase 4 |
| 7 | **Analyst + resilience score** — compare baseline vs during vs recovery, score, emit a report + fixes ("add a PDB", "raise minReplicas") | `src/chaosagent/analyze/report.py` | ✅ pinned score, deterministic suggestion table |
| 8 | **Planner agent** — LLM turns intent into a bounded `ExperimentSpec` (fault + hypotheses + caps) | `src/chaosagent/agents/planner.py` | ✅ read-only MCP stack; typed intent only; one repair turn |
| 9 | **Pre-flight self-check** — `PolicyEngine` **plus** server-side dry-run (Kyverno admission runs on dry-run) | lifecycle PREFLIGHT | ✅ denial at either layer stops the run before injection |

### Verify (on the rig)

`scripts/kind-up.sh --with-rig` (Prometheus + Chaos Mesh + Online Boutique), then:
1. ✅ `chaosagent run --target kind-local --spec examples/experiment-cartservice.json`
   runs a pod-kill against cartservice autonomously,
2. ✅ **auto-aborts within one observe interval** of a synthetic SLO breach (exit 3),
3. ✅ rolls back (CR deleted) and reports a resilience score,
4. ✅ is **blocked by policy** (exit 2, `require-chaos-namespace`) if the target
   namespace lacks `chaos-enabled=true`.

The release-gating test (`tests/test_safety_gate.py`) now also asserts:
> *auto-abort lands within the deadline of a synthetic SLO breach (delete before
> any sleep)* and *an unbound write cannot reach the cluster*.

### Definition of done — met
One command: intent → autonomous experiment → auto-abort → rollback → report on
kind, guardrails intact, no human approval, prod unreachable. The whole loop also
runs LLM-free from a `--spec` file, without the `agent` extra installed.

---

## Phase 2 — Fault library + load + scoring, on a real cloud K8s

**Goal:** broaden faults, add load generation, mature scoring, and prove **cloud
parity** by running the *same* agents against one real cluster (e.g. EKS).

**Status: code complete (components 1–4, 6); the EKS parity run (5) remains.**

> **Build-ready spec:** [`phase-2-plan.md`](phase-2-plan.md) has the numbered
> TDD steps, exact files/signatures, per-fault CR field mappings, and the rig
> verification — point a fresh session there to start implementing. The table
> below is the summary.

### Components to build

| # | Component | Where | Status |
|---|---|---|---|
| 1 | **Full fault library** — extend the composer to `NetworkChaos` (latency/loss/partition), `StressChaos` (CPU/memory), `IOChaos`, `DNSChaos`, `TimeChaos` | `src/chaosagent/faults/` | ✅ typed per-family parameter blocks on `FaultSpec`; per-kind composers on one Kyverno-compatible skeleton; `compose_cr` dispatches every `FaultType` |
| 2 | **Load generation** — compose a k6 `TestRun` CRD (k6-operator, GA); run during an experiment; Prometheus remote-write output feeds the verifier | `src/chaosagent/load/k6.py` | ✅ `spec.load` applies the TestRun after INJECT on the fault's own binding and deletes it on rollback/abort; `require-chaos-namespace-k6` admission gate added |
| 3 | **Resilience scoring maturation** — probes across start/end/continuous windows; a scoring rubric (borrow LitmusChaos' probe model) | `src/chaosagent/analyze/` | ✅ probe kinds tag window + kind; weighted rubric defaults pin the Phase-1 formula |
| 4 | **Scheduling / GameDay mode** — schedule experiments; run a suite | `src/chaosagent/experiment/schedule.py` | ✅ `chaosagent suite`: sequential, stops on abort or operational error by default, `--continue-on-abort`, worst exit code |
| 5 | **Cloud parity** — register a real EKS cluster as a target; deploy the same agents; cloud creds via **IRSA / Pod Identity** (per-pod IAM, least privilege) | `config/rbac/` + registry | ◻ config shipped (`examples/target-eks-staging.json`, IRSA annotation documented on the experimenter SA); the live EKS run remains |
| 6 | **Litmus namespace gate (deferred from Phase 0)** — add the `chaos-enabled=true` admission policy for `litmuschaos.io ChaosEngine`, then re-add the Litmus write grant to the experimenter Role | `config/policies/kyverno/chaos/`, `config/rbac/02-experimenter-role.yaml` | ✅ gate ships with the grant; `test_manifests.py` fails the build if they drift |

### Verify
An **autonomous multi-fault experiment** against a staging service on **EKS**,
with auto-abort intact and k6 load applied during the fault.

### Definition of done
The same agents that pass on kind pass on a real cloud K8s cluster, driving a
multi-fault + load experiment autonomously with the guardrail spine unchanged.

---

## Phase 3 — Autonomous capacity planning

**Goal:** the agent observes utilization, recommends a bounded replica change,
applies it through the same guardrail spine, verifies the steady state, and
**auto-reverts deterministically** on breach — the capacity analogue of
auto-abort. Cost (OpenCost) is a signal, never an authority.

**Status: ✅ complete — live-verified on the kind rig (2026-09-02).**

> **Build-ready spec:** [`phase-3-plan.md`](phase-3-plan.md) has the numbered
> TDD steps, exact files/signatures, the revert-admissibility design, and the
> rig verification. The table below is the summary.

### Components to build

| # | Component | Where | Status |
|---|---|---|---|
| 1 | **Capacity spec + revert-admissible engine rule** — `CapacitySpec` (workload ref, desired replicas, hypotheses, ttl); refuse any change whose *inverse* would breach `replica-cap` (a −50% downscale has a +100% revert) | `src/chaosagent/capacity/spec.py`, `src/chaosagent/policy/engine.py` | ✅ `revert-admissible` rule (engine-only by design); `test_safety_gate.py` proves every admitted change is revertible under the same caps |
| 2 | **Scale executor** — gate-checked dry-run + patch of the `/scale` subresource as the experimenter; **ungated bounded revert** (writes only the recorded previous count, abort-delete philosophy) | `src/chaosagent/execute/scale.py` | ✅ Kyverno `cap-replica-change` matches `/scale`, so the dry-run IS the live self-check; revert works with an expired binding and swallows 404 |
| 3 | **Capacity lifecycle** — PREFLIGHT (engine + server dry-run) → BASELINE → APPLY → OBSERVE settle window → keep on green / **auto-revert on the breaching tick** | `src/chaosagent/capacity/lifecycle.py` | ✅ revert on the breaching tick before any sleep (journal-ordered test); success keeps the change; binding always released |
| 4 | **Deterministic recommender + signals** — utilization vs requests (PromQL) → proportional sizing clamped to the caps; VPA/KEDA/Karpenter read as signals only (writes are Phase 4) | `src/chaosagent/capacity/{signals,recommend}.py` | ✅ pure math beneath the LLM, clamped to replica-cap + revert-admissible floor; property test: never emits a change the engine would deny; VPA targets fold into the rationale |
| 5 | **OpenCost signal** — `httpx` client feeding an estimated monthly delta into recommendations and reports | `src/chaosagent/capacity/opencost.py` | ✅ advisory by construction (any failure → None); rig installs OpenCost with `--with-rig` |
| 6 | **CLI** — `chaosagent recommend` (read-only) and `chaosagent scale --spec` (exit 0 kept / 2 denied / 3 auto-reverted / 1 error) | `src/chaosagent/capacity/runner.py`, `cli.py` | ✅ mirrors the `run` runner + settings pattern; `recommend` deps carry no gate and no executor |
| 7 | **HPA bounds cap (gate before grant)** — Kyverno `cap-hpa-bounds` ships **before** the experimenter gets the HPA write grant, with a manifests pairing test | `config/policies/kyverno/`, `config/rbac/` | ✅ pairing + anti-drift tests in `test_manifests.py`; engine `replica-cap` judges both HPA bounds; `compose_hpa_patch` is a pure builder |

### Verify (on the rig) — ✅ done 2026-09-02
1. ✅ `chaosagent recommend` printed a bounded, reproducible recommendation
   (1→3 proportional, clamped to 1 by `replica-cap`) and wrote nothing (the
   Deployment's resourceVersion was unchanged).
2. ✅ `chaosagent scale` 2→3 (+50%) was kept: steady state held 7/7 baseline
   and 25/25 settle samples, exit 0, and `kubectl get deploy -w` saw exactly
   one spec transition.
3. ✅ An engineered breach (hypothesis `spec_replicas <= 3`, desired 4)
   reverted 3→4→3 on the first breaching settle sample, 0.4 s from detection
   to revert, exit 3.
4. ✅ A 4→2 spec was denied at PREFLIGHT by `revert-admissible` (exit 2, also
   with `--dry-run`); `scripts/verify-guardrails.sh` denies a 6→12 `/scale`
   patch as the experimenter by `replica-cap` and admits a +50% HPA maxReplicas
   change while denying +67% (31 live checks green).
5. ✅ With a synthetic critical alert firing for the namespace, `scale` exited 2
   at PREFLIGHT by `incident-freeze` before any write.

The pass surfaced three latent defects, all fixed with tests: `cap-hpa-bounds`
failed inside Kyverno's `subtract` on every HPA update (operands now coerced
via `to_number(to_string(...))`), the incident probe counted kube-prometheus's
`InfoInhibitor` meta-alert as an incident (meta-alerts and `severity=info` are
now excluded; unlabelled severities still freeze), and the Prometheus client's
5 s keep-alive expiry reopened a connection on every observe tick (now 120 s).
Rig fixes: the OpenCost ServiceMonitor is enabled so Deployments are
attributed a cost, and cartservice is patched for kind at bring-up.

### Definition of done — met
The agent right-sizes a live workload end to end — observe → recommend → bounded
apply → verify → keep (or deterministic revert) — on the kind rig, with the
guardrail spine unchanged and every autonomous change provably revertible under
the same caps that admitted it.

---

## Load tests and the in-cluster agent — ✅ complete

**Goal:** install a small agent in a cluster and ask it capacity questions —
"how many users can this hold before it has to scale?" — as well as chaos
experiments and replica changes.

### Components

| Component | Where |
|---|---|
| `LoadTestSpec` (journey, profile, SLO), in-namespace URL confinement | `src/chaosagent/loadtest/spec.py` |
| The fixed k6 scenario and its ConfigMap | `src/chaosagent/loadtest/scenario.js`, `scenario.py`, `config/load/` |
| Ramp lifecycle: PREFLIGHT → BASELINE → START → RAMP → VERIFY/ABORT → TEARDOWN | `src/chaosagent/loadtest/lifecycle.py`, `ramp.py`, `run.py` |
| Capacity answer, per-step table, scale events, advisory fixes | `src/chaosagent/loadtest/report.py`, `render.py` |
| `apply_load` action, `load-cap` rule, admission twins | `src/chaosagent/policy/engine.py`, `config/policies/kyverno/load/` |
| Run queue, journal, abortable clock | `src/chaosagent/server/runs.py` |
| Backend (spec → lifecycle), HTTP API, `serve`, `agent` client | `src/chaosagent/server/` |
| Image and Helm chart; impersonation pinned to one ServiceAccount | `Dockerfile`, `deploy/helm/chaosagent/`, `config/rbac/03-agent-runtime.yaml` |
| Planner for load tests and replica changes; `plan`, `--intent` | `src/chaosagent/agents/planner.py`, `intent.py` |

### Verified on the rig — 2026-12-08

Through the Helm-installed agent on kind, against Online Boutique:

- **Load test:** `frontend` behind an HPA (1–4 replicas, 50% CPU) — "4 users
  ran on 1 replica before any scaling; the workload scaled up at about 8 users
  (1 → 2 replicas); with autoscaling it held 24 users", three scale events
  placed on the timeline, `raise-hpa-max` suggested. A second run in 5-user
  steps agreed: 5 users before any scaling, scale-up at about 10, 30 held.
- **A blind autoscaler:** with metrics-server stopped the HPA could not read
  CPU. The report showed `HPA 1..4, not active`, said the autoscaler "could
  not act" rather than "did not scale", and suggested `fix-hpa-metrics`.
- **Two runner pods:** a 20-user-step staircase with `parallelism: 2` stopped
  on the SLO at 40 users with both runners alive ("held 20 users on 1 replica
  and broke at about 40").
- **Experiment:** a one-third pod kill on `cartservice` held its steady state,
  100/100.
- **Guardrails:** an out-of-scope namespace and a +200% replica change were
  denied at PREFLIGHT (exit 2); an 11-runner load test was refused as an
  invalid spec (HTTP 400).
- **Stopping:** an abort mid-ramp removed the `TestRun`; deleting the agent's
  pod mid-test removed it before the pod exited; a `SIGKILL` mid-test was
  swept by the restarted container and the run recorded as `interrupted`. An
  unplanned one too: the host under the cluster restarted while a run was in
  progress, and when the node came back the agent started cleanly, found
  nothing left applied, and recorded the run as `interrupted`.
- **Planner:** a plain-English question produced a valid, in-scope
  `LoadTestSpec` (it found the Service, port and real paths on its own) that
  passed the policy engine and the server-side dry-run, and ran. "Run
  cartservice with one replica fewer and make sure it stays available"
  produced a 3 → 2 change with two availability hypotheses; the agent
  pre-flighted it, applied it, watched it settle and kept it.

Defects the pass caught and fixed: a fault that was admitted but never injected
was scored as if it had run (now "never took effect", resilience "not
measured"); Ctrl-C or `SIGTERM` could leave a fault, load or unverified scale
in place (every lifecycle now tears down on interrupt); an unpullable k6 image
looked like a healthy run.

Four more, all in what a load test reports, from one run with two runner pods
that claimed "held 60 users" while 30 were running:

- k6 counts a threshold's warm-up from the start of the test, so only the
  first step had one. Two seconds into the second step one runner aborted on a
  handful of slow requests. Each step's threshold now waits for that step's
  own start plus the warm-up.
- The operator reports `started` until every runner is done, so the lost
  runner was invisible and the test went on attributing the full planned load
  to the survivor. The lifecycle now counts exited runner pods on every tick
  and stops on the first.
- A step that ran to its end over the SLO counted as held. A level is now held
  only if its whole step met the SLO, the test stops at the first step that
  did not, and the table marks it `over SLO`.
- An HPA that could not read its metric was reported as one that chose not to
  scale (see "a blind autoscaler" above).

A review of the whole change then found thirteen more, fixed with tests and
re-run on the rig. The ones that could have produced a wrong answer or a stuck
agent:

- A crashed load generator read as the workload's limit. A runner pod's exit
  code now decides: 99 is k6 stopping on a threshold; anything else (killed
  for memory, a script error, a `TestRun` deleted from outside) fails the run
  with no capacity figure.
- A spec could ask for a billion-step staircase and exhaust the agent's memory
  being counted, or for more runner pods than users. Both are refused when the
  spec is read.
- With TLS on, one client that connected and said nothing blocked the API and
  the kubelet's probes. The handshake now runs per connection, under a timeout.
- Run records claimed cleanups that had not happened: an abort whose delete
  failed, a restart whose sweep failed, an interrupted replica change. Each
  now says what is actually known.
- A full data directory killed the run worker; a single dropped poll failed
  `agent submit`; an unwritable `--output` path threw away a finished plan.

Not verified here: network faults (the sandbox kernel has no `sch_netem`), and
the `kind-up.sh` additions for metrics-server and the remote-write receiver,
which could not be exercised where the Helm repositories are unreachable.

---

## Phase 4a — Clusters on any cloud, and VM groups — ✅ complete

**Goal:** run the same agents against a cluster on EKS, AKS, GKE or on-prem,
and against groups of VMs on AWS, Azure, GCP or on-prem, without a second
safety spine. Guide: [`multi-cloud-and-vms.md`](multi-cloud-and-vms.md).

The VM design changed from the earlier sketch (chaosd driven over SSM Run
Command). VMs now go through Chaos Mesh's `PhysicalMachineChaos` and chaosd
over mTLS, which keeps every VM fault on the existing path: engine, gate,
Kyverno dry-run, executor, observe loop, auto-abort, sweep and the installed
agent. No code calls a cloud API.

### Components

| Component | Where |
|---|---|
| `Target.kube_context`, per-kind providers, per-cloud workload identity | `src/chaosagent/domain/targets.py` |
| `--context` defaulting and conflict refusal (exit 2) | `src/chaosagent/resolve.py`, `src/chaosagent/cli.py` |
| `PhysicalMachineChaos` composer, `compose_for_target`, `process_kill` | `src/chaosagent/faults/machines.py`, `faults/__init__.py`, `domain/actions.py` |
| VM-group checks in the lifecycles (no load, no load tests, no scaling) | `src/chaosagent/{experiment,loadtest,capacity}/` |
| `require-registered-machines`, `require-local-cluster` and the `PhysicalMachineChaos` kinds in the chaos policies | `config/policies/kyverno/chaos/` and the chart copies |
| Experimenter grant on `physicalmachinechaos` plus the cluster-wide `use` verb | `config/rbac/02-experimenter-role.yaml`, `04-experimenter-machines.yaml` |
| The installed agent serving a VM group beside its cluster | `src/chaosagent/server/`, Helm `machines.*` values |
| Install on any cluster; onboard a VM; local VM rig | `scripts/install-cluster.sh`, `add-vm.sh`, `install-chaosd.sh`, `vm-rig-{up,down}.sh`, `deploy/vm-rig/` |

### Verified on the rig — 2026-12-24

On kind with Chaos Mesh 2.8.10, against two Ubuntu containers that went
through `add-vm.sh` and `install-chaosd.sh` (chaosd v1.7.1):

- CPU stress hit exactly one of the two machines (50%). chaosd was called
  over mTLS from a node, and the controller undid the fault with
  `DELETE /api/attack/<uid>` at the 60 s duration. Score 100/100, exit 0.
- Memory stress and a 200 ms ± 20 ms delay to one host passed and left no
  process or qdisc behind.
- A `process_kill` of node_exporter and a partition from Prometheus each
  breached the hypothesis and were deleted on the same tick (exit 3).
- All six VM fault types passed the CRD schema, Chaos Mesh's webhook and
  Kyverno in a server-side dry-run.
- Refused: a pod fault on the VM group (exit 2), a raw `spec.address` and a
  cross-namespace selector (Kyverno), a mismatched `--context` (exit 2), and
  machine registration by the experimenter (RBAC). Without the `use` grant,
  Chaos Mesh's webhook refuses every `PhysicalMachineChaos`.
- Machine faults probed as the experimenter: 11 shapes refused
  (raw address, `remoteCluster`, `physicalMachines` in its own and another
  namespace, another namespace, `user_defined`, `file-delete`, `clock`,
  `recoverCmd`, raw stress-ng options on both stressors), the six composed
  faults admitted. A `Schedule` wrapping `user_defined` never got its fault
  created.
- No fault of any kind can be sent to another cluster (`spec.remoteCluster`),
  directly or through a `Schedule` (`require-local-cluster`).
- The limits hold without Kyverno. With it removed, the native policies judged
  46 probes and 17 composed faults and scaling changes correctly. Across a
  Kyverno comeback that emptied its rule list, 438 of 438 forbidden requests
  were refused; without them, everything was admitted in that window. With
  three replicas, killing the lead pod admitted nothing forbidden.
- chaosd's plain-HTTP port is unreachable from the cluster, and the mTLS port
  answers 401 without a client certificate.

Defects found and fixed in the pass: `--host` binds both of chaosd's
listeners, so loopback-only HTTP hid the mTLS port as well (the installer now
binds all interfaces and firewalls the HTTP port), and two report suggestions
spoke only of pods. Found and documented: chaosd's network faults filter IPv4
only, so on a dual-stack network traffic over IPv6 slips past them. Not run:
`network_loss` live (dry-run only), and any real EKS/AKS/GKE cluster or cloud
VM.

---

## Next

Phases 0–3, load tests, the in-cluster agent and Phase 4a are complete. Open,
in this order:

1. **Cloud parity** — the same agents against real staging infrastructure:
   an EKS cluster (`examples/target-eks-staging.json`, IRSA on the
   experimenter SA), then AKS and GKE, then a VM group on each cloud
   (`examples/target-{aws,azure,gcp}-vms-staging.json`). Blocked on live
   infrastructure: the only EKS context on hand no longer resolves.
2. **The rest of Phase 4** (below) — needs its own build-ready plan
   (`phase-4-plan.md`) before a session starts on it.

## Later (context only)

- **Phase 4** — cloud-service faults via AWS FIS / Azure Chaos Studio;
  **Temporal** for durable multi-hour runs; the human-escalation path for prod
  (scoped, time-boxed credential); Karpenter/KEDA/VPA *writes* (cluster-scoped
  credentials need their own gate design); web dashboard.

## Key reference
**ChaosEater** (`ntt-dkiku/chaos-eater`, arXiv:2501.11107) — the closest prior
art: an LLM-driven full chaos cycle on K8s with Chaos Mesh. Worth studying for the
Phase 2 fault library and scoring model.
