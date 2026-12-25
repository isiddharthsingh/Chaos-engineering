# Architecture

## Design principle: defense in depth

The LLM's judgement is the *innermost* layer, never the only one. Because
dev/staging runs are fully autonomous (no per-run human approval), the outer
layers carry the full safety burden and all exist before the first autonomous
run:

1. **Deterministic, self-reverting fault engines** — Chaos Mesh / LitmusChaos /
   k6. Faults carry their own `spec.duration` and revert without the agent.
2. **Policy-engine pre-flight check** (`src/chaosagent/policy`) — the machine-speed
   "second signer" that replaces the human approval gate. Deterministic.
3. **RBAC / IAM least privilege** (`config/rbac`) — tiered ServiceAccounts;
   experimenter write access is namespaced by construction.
4. **Environment scoping** — dev/staging only; **prod excluded by a separate
   credential** that holds no chaos permissions.
5. **Observability auto-abort** (`src/chaosagent/observe`) — deterministic CR
   delete on the breaching tick of an SLO check, beneath the LLM.
6. **LLM judgement** (`src/chaosagent/agents`) — reasons about intent and results,
   but can never step outside the layers above.

Any single layer failing still bounds the blast radius.

## The experiment lifecycle (one durable state machine per run)

```
intent -> PLAN -> [policy pre-flight self-check] -> baseline steady-state check
      -> INJECT fault (+ optional load) -> OBSERVE loop (PromQL)
      -> verify hypothesis / AUTO-ABORT on SLO breach
      -> ROLLBACK -> REPORT (resilience score + fixes) -> LEARN
```

Mirrors the Chaos Toolkit spec (steady-state hypothesis -> method -> rollback)
and LitmusChaos probes — proven, not invented.

## Multi-agent decomposition

Built on Claude Agent SDK subagents. Phase 0 ships the **Observer** in read-only
mode; the rest arrive with the lifecycle in Phase 1+.

| Agent | Role |
|---|---|
| Orchestrator | Turns user intent into a set of experiments; owns the run. |
| Planner | Designs one test from plain English on read-only tools: an experiment (hypothesis as PromQL thresholds, fault type, blast-radius caps), a load test (journey, user profile, SLO) or a bounded replica change. Emits a typed spec — never a raw destructive call, never a load script. `--intent` on `run`/`loadtest`/`scale`, or `plan` to get the spec without running it. |
| Safety/Policy checker | Deterministic (policy engine + Kyverno/RBAC) + an LLM sanity pass; blocks prod/out-of-scope targets. |
| Executor | Applies the CRD via a permissioned MCP channel; drives k6/Locust load. |
| Observer | Continuously queries Prometheus/Grafana; on SLO breach triggers the native engine stop — the deterministic auto-abort. |
| Analyst | Post-run: correlates metrics/traces/logs, computes a resilience score, writes report + fixes. |
| Capacity-Planner | Separate flow: right-sizing via Karpenter/HPA/KEDA/VPA within policy caps. |

## The permission gate

`PermissionGate` is the single write gatekeeper for both paths: every MCP tool
call passes through `check()` (installed as the SDK's `can_use_tool` callback),
and the direct-client executor path calls `authorize_write()`. Reads always
pass; classification is default-deny — a tool is treated as a write unless its
name tokens positively mark it a read. In **EXPERIMENT** mode a write is
admitted only while a policy-approved, state-changing `ProposedAction` is
**bound** to the gate's single slot (`bind()` returns an `ActionBinding` that
expires with the action's TTL), and only into the bound action's namespace.
The abort/rollback delete is deliberately *not* gated — moving toward safety
must never be blockable by an expired binding.

## The policy engine (pre-flight self-check)

`PolicyEngine.evaluate(ProposedAction) -> PolicyDecision` is deterministic and
side-effect free. It judges the *resolved* action — `chaosagent.resolve.resolve_action`
first overrides the environment, target kind, and namespace scope from the
registry, so a caller cannot spoof `environment: dev` for a prod target. Rules
(ids match the Kyverno ClusterPolicy names):

| Rule id | Enforces |
|---|---|
| `env-scope` | No state change against a prod target. Unconditional — not a config knob. |
| `require-namespace-scope` | State-changing actions must name their namespace. Cloud-account targets are exempt; a VM group is scoped by namespace like a cluster. |
| `namespace-scope` | The namespace must be within the target's `allowed_namespaces`. |
| `require-chaos-namespace` | Fault injection **and load** only in `chaos-enabled=true` namespaces. |
| `replica-cap` | Capacity actions bounded to ±`max_replica_pct_change` — direct scales AND each HPA bound (`HpaBoundsChange` reuses `ReplicaChange` per bound). |
| `fault-duration-cap` | Faults self-revert within `max_fault_duration_seconds`. |
| `fault-blast-radius` | A fault targets at most `max_fault_ratio` of matched pods (or machines). |
| `require-ttl` | Chaos/load actions declare a bounded TTL under the ceiling. |
| `single-experiment` | One chaos experiment at a time per target. |
| `incident-freeze` | No state-changing action (chaos or capacity) while an alert/incident is firing. The live probe (`observe/incident.py`, shared by both runners) counts alerts firing for the namespace, excluding the kube-prometheus meta-alerts `Watchdog` and `InfoInhibitor` and `severity=info`; an alert with no severity label still freezes (fail closed). |
| `revert-admissible` | A capacity change whose *inverse* would breach `replica-cap` is refused (downscale floor `desired >= current / (1 + cap)`) — direct scales and each HPA bound alike — so the auto-revert is admissible by construction. |

Every structural rule except `single-experiment` and `revert-admissible` has a
Kyverno admission twin under `config/policies/kyverno` (`cap-replica-change` —
which matches the `/scale` subresource, so a scale dry-run is a live policy
check — `cap-hpa-bounds`, `cap-k6-parallelism`, `cap-blast-radius`,
`require-chaos-namespace` — plus its `-k6` and `-litmus` twins for kinds the
chaos policies don't match — and `require-experiment-ttl`), so the caps hold
even if the agent's own pre-flight is bypassed. The three capacity and load
caps (`cap-replica-change`, `cap-hpa-bounds`, `cap-k6-parallelism`) bind the
agent's write identity only: unscoped, the replica cap refused the cluster's
own HorizontalPodAutoscaler a 1 → 2 scale-up during a load test, and a
guardrail on the agent must not disable the autoscaling it is there to study.
`revert-admissible` is deliberately engine-only: the agent's auto-revert is the
only thing it protects. The reverse holds for `require-registered-machines`,
which is Kyverno-only. It refuses a `PhysicalMachineChaos` that reaches past
the machines registered in its own namespace (`spec.address`,
`selector.physicalMachines`, another namespace), that uses an action outside the six the composer emits, or that carries a command or
raw stress-ng flags. RBAC cannot separate one `spec.action` from another, and
the CRD accepts `user_defined`, which runs any command as root. The composer
never emits these shapes, so there is nothing for an engine rule to judge. The
policy binds every identity, because the machine fault inside a `Schedule` or
`Workflow` is created by Chaos Mesh rather than by the agent.
`require-local-cluster` is Kyverno-only for the same reason: it refuses
`spec.remoteCluster` on every Chaos Mesh kind that has it, because a fault sent
to another cluster escapes the opt-in, the caps and the environment tier it was
judged by.

**The core limits also run inside the API server.** Kyverno is a pod, and it
can stop enforcing. Its gates fail closed while it is down, but if it has seen
no request for about 100 seconds and then starts again, it first publishes an
empty rule list, and until it refills it the API server admits everything
(v1.13.4, reproduced on the kind rig). `config/policies/native/guardrails.yaml`
repeats the namespace opt-in, blast radius, duration, remote-cluster, machine,
runner-pod and replica limits as ValidatingAdmissionPolicies, which the API
server evaluates itself. Both sets must agree. They need Kubernetes 1.30.
Deletes, and the updates that undo a fault, are never matched. An earlier
version only asked whether Kyverno's rule list was filled; it let 2 of 358
requests through at the moment the list changed, so the limits are enforced
directly instead. `scripts/install-cluster.sh` also runs three Kyverno
admission pods with a disruption budget, so that one restarting does not block
faults and HPA updates.

Caps live in `config/policies/engine.yaml` (single source of truth). The Kyverno
bundle and the native policies mirror the structural rules server-side; `tests/test_manifests.py` fails
the build if they drift.

## Fault library, load, and scoring

`compose_cr` (`src/chaosagent/faults`) dispatches every `FaultType` to a
per-kind Chaos Mesh composer (PodChaos, NetworkChaos, StressChaos, IOChaos,
DNSChaos, TimeChaos), each built on one Kyverno-compatible skeleton: `mode:
fixed-percent` (never `all`), value ≤ 50 by policy, `duration` always set, and
a bounded blast radius — an empty label selector is refused, as is an empty
DNSChaos pattern list (which would fault *every* domain). Family-specific knobs
live in typed parameter blocks on `FaultSpec` (`network`/`stress`/`io`/`dns`/
`time`); a validator requires exactly the block matching the fault type, so the
planner's JSON contract updates with the schema.

k6 load (`src/chaosagent/load`) composes a `TestRun` referencing a
**pre-existing** script ConfigMap (creating ConfigMaps is a write the
experimenter RBAC deliberately does not grant); the CR is self-bounding like a
fault (`--duration` from the spec, `cleanup: post`), and parallelism is capped
on the model since load does not pass the fault-ratio rule. When `spec.load` is
set, PREFLIGHT server-side dry-runs the TestRun alongside the fault CR and
probes that the script ConfigMap exists (a TestRun referencing a missing one is
admitted but starts no load), so a doomed run is refused before any injection;
the lifecycle then applies it right after INJECT **on the same policy-approved
binding** as the fault (the gate stays single-slot) and deletes it alongside
the fault CR on rollback and on abort. `TestRun` has its own
`require-chaos-namespace-k6` admission gate because the chaos policies match
Chaos Mesh kinds only.

The analyst scores each hypothesis over Litmus-style probe kinds — `start`
(one-shot before inject), `continuous` (fault and recovery windows), `end`
(one-shot after recovery) — with a weighted rubric (`ProbeWeights`) whose
default (0 / 0.6 / 0.4 / 0) pins the Phase-1 formula exactly; overall score =
min across hypotheses, capped at 30 on abort.

### VM groups

A `vm_group` target is a namespace of Chaos Mesh `PhysicalMachine` objects, one
per VM running chaosd, plus the context of the cluster whose Chaos Mesh
drives them. `compose_for_target` sends the same `FaultSpec` to
`compose_physicalmachinechaos` instead of the pod composers. It uses the same
skeleton (fixed-percent, value ≤ 50, duration set, `selector.namespaces` = the
experiment's own namespace) and sets `spec.action` and its parameter block:
`stress-cpu`, `stress-mem`, `network-delay`, `network-loss`,
`network-partition` or `process` (`FaultType.PROCESS_KILL`, VM-only). VM
network faults must name an interface and one destination (IPv4 address, CIDR
block of /8 or narrower, or hostname), because a fault on all of a machine's traffic
would also cut off the controller that has to undo it. Pod-only fault types,
`container_names` and `load` are refused for a VM group, and load tests and
replica changes refuse non-Kubernetes targets. The Chaos Mesh controller calls
chaosd on each selected machine over mTLS and undoes the fault when the
duration ends or the CR is deleted, so the observe loop, auto-abort and
rollback are unchanged. Setup and limits are in
[`multi-cloud-and-vms.md`](multi-cloud-and-vms.md).

## The capacity lifecycle (Phase 3)

The second action family through the same spine. `chaosagent scale` drives:

```
CapacitySpec -> PLAN -> PREFLIGHT (registry -> incident probe -> live replica
      read -> engine -> bind -> /scale server-side dry-run) -> BASELINE
      -> APPLY -> OBSERVE settle window -> VERIFY (change kept)
                                         | REVERT on the breaching tick
      -> REPORT -> DONE | FAILED
```

Three properties carry the safety story:

- **Revert-admissible by construction.** The `revert-admissible` engine rule
  refuses at PREFLIGHT any change whose inverse the caps would deny (a −50%
  downscale is capped, but its revert would be +100%), so the deterministic
  auto-revert can never be blocked by our own guardrails. The release-gating
  safety test proves the property over a grid: every admitted change's revert
  is also admitted.
- **The auto-revert mirrors the abort delete.** It runs on the breaching tick
  before any sleep, is not gate-checked (moving toward the recorded known-good
  count must not be blockable by an expired binding), and only ever moves
  toward `applied.previous` — directly when admissible, or in cap-compliant
  steps when the live count drifted after apply (the admission cap judges
  against the live count, so a drifted direct revert could otherwise be denied
  by our own guardrail). Kyverno still sees every patch — belt and suspenders,
  not a bypass. Success keeps the change: a verified right-size is the
  deliverable. A revert that cannot be confirmed is surfaced (`revert_error`,
  exit 1, `final_replicas: null`) — never reported as a completed revert.
- **Cost is a signal, never an authority.** `chaosagent recommend` is read-only
  (its dependency set carries no gate and no executor): utilization vs requests
  feeds a deterministic proportional recommender clamped to `replica-cap` AND
  the revert-admissible floor — a property test asserts it can never emit a
  change the engine would deny. OpenCost supplies an advisory monthly delta
  (any failure yields "no data", never an error); VPA targets fold into the
  rationale read-only. VPA/KEDA/Karpenter *writes* are Phase-4 decisions —
  Karpenter's NodePool is cluster-scoped and would break the namespaced-write
  invariant.

HPA bounds are the second capacity write family, shipped gate-before-grant:
the `cap-hpa-bounds` admission policy (same ±50% shape) lands before the
experimenter's `horizontalpodautoscalers` grant, and `test_manifests.py` fails
the build if the pairing drifts. This phase recommends bounds
(`set-hpa-bounds` in reports); it does not move them autonomously.

## The load-test lifecycle

"How many users can this hold before it has to scale?" is the third action
family through the spine (`src/chaosagent/loadtest`, action type `apply_load`):

```
spec -> PLAN -> PREFLIGHT (registry -> live probes -> engine incl. load-cap
      -> bind -> TestRun server-side dry-run -> installed-script check)
      -> BASELINE -> START (k6 runner up) -> RAMP (tick: users, replicas, SLO)
      -> VERIFY | ABORT on breach -> TEARDOWN (delete + unbind) -> REPORT
```

- **The model never writes a load script.** `LoadTestSpec` declares a journey
  (HTTP requests to Services in the spec's own namespace — other namespaces
  and external hosts are refused at validation, and bare hosts are rewritten
  to `<service>.<namespace>.svc`), a profile (staircase or explicit steps) and
  an SLO. One reviewed script, `scenario.js`, interprets it; it is installed
  as a ConfigMap by the operator, and PREFLIGHT refuses to start if the
  installed copy is not the one this version ships.
- **Self-bounding twice over.** The profile is finite, and k6 enforces the SLO
  thresholds on itself (per step, each with its own warm-up), so the load ends
  even if the agent is gone. The lifecycle reads the same numbers on every
  tick (k6 pushes them to Prometheus by remote write) and deletes the
  `TestRun` on the breaching tick.
- **Planned users must be running users.** k6 enforces its thresholds per
  runner pod, and the operator reports `started` until every runner is done,
  so a single runner stopping early is invisible in the `TestRun`. The
  lifecycle reads the exited runner pods on every tick and ends the test on
  the first one, rather than attribute the full planned load to the survivors.
  The pod's exit code says why: 99 is k6 stopping on a threshold (a measured
  limit); anything else is the load generator failing, and the run is failed
  with no capacity figure instead of reporting where the generator died.
- **The answer comes from what was observed.** Each tick records the planned
  users and the workload's replica count; a rise is a scale event attributed
  to the users running at that moment. A level counts as held only if its
  whole step met the SLO; the test stops at the first step that did not. The
  report states users before the first scale-up, each scale event, the
  sustained maximum, the breaking point if there was one, and advisory fixes
  (for example `raise-hpa-max` when the HPA hit its ceiling, or
  `fix-hpa-metrics` when the HPA could not read the metric it scales on).
- **Caps.** `load-cap` bounds users, duration and runner pods
  (`engine.yaml`); `cap-k6-parallelism` is the admission twin for runner pods,
  scoped to the agent's identity; `require-chaos-namespace-k6` confines
  `TestRun`s to opted-in namespaces.

See [`load-testing.md`](load-testing.md) for the operator's view.

## The installed agent

`chaosagent serve` (`src/chaosagent/server`) runs the three lifecycles inside
the cluster behind a small HTTP API; [`in-cluster-agent.md`](in-cluster-agent.md)
is the install and operations guide.

- **Same code path.** A submitted spec is validated into the same typed model
  and handed to the same lifecycle with live dependencies; the agent registers
  exactly one target (its own cluster) from its configuration, with no default
  environment tier.
- **One run at a time.** A single worker drains a bounded queue, matching the
  gate's single binding slot and the `single-experiment` rule. Records are
  journalled one file per run.
- **Stopping is always possible.** The run's clock is abortable: an abort, a
  `SIGTERM` or a shutdown interrupts the lifecycle wherever it is sleeping,
  and every lifecycle's interrupt path tears down the fault or load (or
  reverts an unverified replica change) and releases the binding before it
  lets go. On start-up the agent sweeps its namespaces for anything a killed
  process left and marks unfinished runs `interrupted`; nothing is resumed.
- **Identity.** The pod runs as `agent-observer` and impersonates
  `agent-experimenter` for writes; its right to impersonate is a namespaced
  Role pinned to that one ServiceAccount, so the Kyverno policies that bind the
  experimenter's identity bind the agent exactly as they bind the CLI.
- **No model in the cluster.** The image installs the `cluster` extra
  (Kubernetes client only). Planning is a client-side act that yields a spec.
- **The API is a control surface.** Bearer-token auth on every route but the
  probes, refusal to bind a non-loopback address without a token, request size
  and queue limits, optional TLS.

## Credential / safety model

- **One ServiceAccount per capability tier**, RBAC-scoped: `agent-observer`
  (get/list/watch only), `agent-experimenter` (create chaos CRs + patch replicas
  in labelled namespaces only). Never cluster-admin.
- Cloud access via **IRSA / Pod Identity / Workload Identity** (per-pod IAM).
  On EKS the experimenter SA carries an `eks.amazonaws.com/role-arn` annotation
  pointing at a least-privilege role (documented in
  `config/rbac/00-namespace-and-serviceaccounts.yaml`), and the cluster is
  registered as a `staging` target (`examples/target-eks-staging.json`) whose
  credential holds a role-ARN *reference*, never a key. AKS and GKE targets
  carry `azure_client_id` / `gcp_service_account` the same way, and a target
  cannot carry another cloud's identity. The K8s RBAC is identical on kind,
  EKS, AKS and GKE; only the cloud IAM edge differs.
- **A target is bound to its cluster.** It records the kubeconfig context that
  reaches it, and a `--context` naming another cluster is refused, so a
  target's tier and namespace scope are never applied to a different cluster.
- **VMs: chaosd over mTLS, no SSH and no cloud API.** chaosd on each VM accepts
  only clients holding a certificate from the cluster's chaosd CA (its
  plain-HTTP port serves no faults and `install-chaosd.sh` blocks it). An
  operator registers each machine as a `PhysicalMachine`; the experimenter can
  create `physicalmachinechaos` in labelled namespaces and holds the
  cluster-wide `use` verb that Chaos Mesh's own admission webhook requires
  (`config/rbac/04-experimenter-machines.yaml`), but it cannot write
  `physicalmachines`, so it cannot add a machine to its own scope.
- **Kyverno admission policies** replace the human approval gate for autonomous
  runs — the machine-speed second signer at the cluster boundary.
- **Environment scoping is the autonomy boundary.** prod is excluded by separate
  credentials with no chaos permissions; reaching prod requires a human to issue
  a scoped, time-boxed credential (Phase 4).
- **Pre-flight self-check.** Before each run the agent validates its plan against
  the policy bundle (engine + `kubectl --dry-run=server` / Kyverno CLI) and
  refuses to proceed if it would be denied.
- Every action is logged immutably (agent transcript + K8s audit + CloudTrail).

## Runtime

Python + Claude Agent SDK. `uv` / `pytest` / `ruff` / `mypy` are the
build-test-lint gates. Files kept under 500 lines; inputs validated at
boundaries with pydantic.
