# Load tests — "how many users before it has to scale?"

`chaosagent loadtest` ramps simulated users at one workload, in steps, and
watches three things on every tick: how many users are running, how many
replicas the workload has, and whether its users are still being served within
the SLO. From that it reports:

- how many users ran on the starting replicas before anything scaled,
- the number of users at which the workload scaled up, and each later scale-up,
- how many users it held once autoscaling had done its work,
- where it broke, if it broke.

A run on the local rig (Online Boutique `frontend`, HPA 1–4 replicas at 50%
CPU) looks like this:

```
load test  : how many shoppers can one frontend replica hold before it must scale
workload   : deployment/frontend  replicas 1 -> 4 at peak  (HPA 1..4)
state      : DONE (PROFILE COMPLETED)
answer     : 4 users ran on 1 replica before any scaling; the workload scaled up
             at about 8 users (1 -> 2 replicas); with autoscaling it held 24 users.
steps      :
   users  status       replicas  cpu    p95      errors  req/s
       4  completed    1         44%    15ms     0.0%    5.6
       8  completed    1->2      61%    16ms     0.0%    13.6
      12  completed    2         48%    87ms     0.0%    20.9
      16  completed    2->3      50%    472ms    0.0%    27.4
      20  completed    3         49%    68ms     0.0%    37.3
      24  completed    3->4      51%    100ms    0.0%    44.5
scaling    :
  - at about 8 users (t+80s): 1 -> 2 replicas
  - at about 16 users (t+201s): 2 -> 3 replicas
  - at about 24 users (t+291s): 3 -> 4 replicas
per replica: about 4 users before anything scaled
suggested fixes:
  - [raise-hpa-max] The HPA reached its maxReplicas (4) during the test; beyond
    that load there is no headroom left to scale into.
```

A "user" is one simulated person repeating the journey you declare, pausing
between passes (`think_time_seconds`). The numbers are only as realistic as
that journey: a single `GET /` measures something different from browse,
add-to-cart, checkout.

## What you need in the cluster

| Requirement | Why |
|---|---|
| The [k6 operator](https://github.com/grafana/k6-operator) | It runs the load generator as a `TestRun`. |
| The scenario script ConfigMap in each namespace you test | The agent may not create ConfigMaps. Install it with `chaosagent loadtest-script --namespace <ns> \| kubectl apply -f -`; the Helm chart does this for every namespace it is given. |
| Prometheus with `--web.enable-remote-write-receiver` | k6 pushes its request timings there. Without it the test still runs and still sees scaling, but latency and error-rate SLOs cannot be read. |
| kube-state-metrics scraped by that Prometheus | Replica counts, HPA bounds, and whether the HPA can act. |
| metrics-server, if the workload has a CPU or memory HPA | The HPA reads its metric from it. With it missing the HPA shows `<unknown>` and never scales; the report then says the autoscaler *could not act* rather than that it chose not to, and suggests `fix-hpa-metrics`. |
| `chaos-enabled=true` on the namespace | The same opt-in every fault needs. You label the namespace; nothing does it for you. |

`scripts/kind-up.sh --with-rig` sets all of this up locally.

## The spec

```json
{
  "title": "how many shoppers can the frontend hold before it has to scale",
  "target_id": "kind-local",
  "namespace": "boutique",
  "workload": {"kind": "deployment", "name": "frontend"},
  "journey": {
    "requests": [
      {"name": "home", "url": "http://frontend/"},
      {"name": "product", "url": "http://frontend/product/OLJCESPC7Z"}
    ],
    "think_time_seconds": 1.0
  },
  "profile": {
    "staircase": {"start_users": 5, "step_users": 5, "max_users": 30,
                  "hold_seconds": 45, "ramp_seconds": 10}
  },
  "slo": {"p95_ms": 1500, "max_error_rate": 0.05},
  "ttl_seconds": 900
}
```

- **`workload`** is what gets watched for scaling: the Deployment or
  StatefulSet behind the Service, not the Service.
- **`journey.requests`** may only address Services in the spec's own
  namespace. `http://frontend/` is rewritten to
  `http://frontend.boutique.svc/` before k6 sees it; other namespaces and
  anything outside the cluster are refused when the spec is loaded.
- **`profile`** is either a `staircase` (equal steps up to a ceiling — the
  breakpoint test) or explicit `steps` (a spike is one tall step with a short
  ramp, a soak is one long step). Hold each step for at least as long as your
  autoscaler takes to react, or a scale-up is attributed to the next step.
- **`slo`** is the automatic stop. k6 enforces it on itself, and the agent
  checks it on every tick; where it breaks is the breaking point in the report.
  A spec needs an `slo`, `hypotheses` (PromQL threshold checks), or both.
  Each step is judged on its own requests: a level counts as *held* only if
  the whole step met the SLO, and the test stops at the first step that did
  not instead of going on to load a workload that has already failed.
- **`stop_on_autoscale: true`** ends the test at the first scale-up, when "when
  does it have to scale" is the whole question.
- **`ttl_seconds`** must cover baseline + start timeout + the whole profile.

`examples/loadtest-frontend.json` and `examples/loadtest-checkout-spike.yaml`
are complete specs; YAML and JSON are both accepted.

## Running it

```bash
# Pre-flight only: the policy engine and a server-side dry-run; no load.
chaosagent loadtest --target kind-local --spec examples/loadtest-frontend.json --dry-run

# The test.
chaosagent loadtest --target kind-local --spec examples/loadtest-frontend.json \
    --prom-url http://localhost:9090 \
    --k6-remote-write-url http://prometheus.monitoring.svc:9090/api/v1/write \
    --output report.json
```

`--prom-url` is where *this process* reads Prometheus; `--k6-remote-write-url`
is where k6, running *inside* the cluster, writes to. They are usually
different addresses for the same server.

Exit codes: `0` the profile ran, or stopped at autoscale as asked · `3` it
stopped on a breach (the breaking point is in the report) · `2` refused by
policy · `1` an operational error.

### From a question instead of a spec

With the `agent` extra installed, the planner writes the spec. It inspects the
namespace read-only (workloads, Services, the HPA, current metrics) and can
change nothing; what it produces goes through the same policy engine and
dry-run as a hand-written spec.

```bash
# Plan and run in one step; the planned spec is printed before anything starts.
chaosagent loadtest --target kind-local --namespace boutique \
    --intent "how many users can the frontend hold before it has to scale"

# Or plan first, read it, then run it.
chaosagent plan --kind loadtest --target kind-local --namespace boutique \
    --intent "how many users can the frontend hold before it has to scale" \
    --output planned.json
chaosagent loadtest --target kind-local --spec planned.json
```

`chaosagent plan --kind experiment|loadtest|capacity` works for all three kinds
of test. The planner runs on the model named by `--model` or `CHAOSAGENT_MODEL`.

## What stops a test

| Stop | Meaning | Exit |
|---|---|---|
| `completed` | The whole profile ran. | 0 |
| `autoscaled` | The workload scaled up and the spec set `stop_on_autoscale`. | 0 |
| `slo_breach` | The agent saw the SLO break in the k6 metrics: on consecutive ticks inside a step, or over a step taken as a whole. | 3 |
| `hypothesis_breach` | One of the spec's own PromQL conditions broke. | 3 |
| `engine_stopped` | k6 stopped itself on its own SLO thresholds (a runner pod exited with k6's code 99). With several runner pods (`parallelism`), each enforces the SLO on its own share of the requests; the test ends as soon as *one* exits, because the rest would be carrying only part of the planned users. | 3 |

A runner pod that exits for any other reason — killed for memory (137), a
script error, an early exit with no error — or a `TestRun` that something else
deleted, is the load generator failing, not the workload reaching a limit.
The run ends `failed` (exit 1) with that reason and **no capacity figure**,
rather than report the level the generator died at as a breaking point.

On a breach the `TestRun` is deleted on the same tick. Ctrl-C, `SIGTERM` and
`chaosagent agent abort` all tear the load down before the process lets go.
If a process is killed outright, the leftover `TestRun` still ends at the end
of its profile; `chaosagent sweep --target <id>` removes it straight away, and
an installed agent sweeps on start-up.

## Guardrails

A load test is a state-changing action and goes through the same spine as a
fault: registry → policy engine → permission gate → server-side dry-run →
executor.

| Rule | Bound |
|---|---|
| `load-cap` | At most 2000 users, 1800 seconds of load and 10 runner pods (`config/policies/engine.yaml`). |
| `cap-k6-parallelism` (Kyverno) | The admission-side twin for runner pods, scoped to the agent's identity. |
| `require-chaos-namespace-k6` (Kyverno) | A `TestRun` is only admitted in a `chaos-enabled=true` namespace. |
| `namespace-scope`, `require-chaos-namespace`, `env-scope`, `incident-freeze`, `single-experiment`, `require-ttl` | As for faults: an in-scope, opted-in namespace, never prod, nothing while an alert is firing, one action at a time, a bounded lifetime. |
| Spec validation | In-namespace URLs only, at most 60 steps and 20 requests, a stop condition is mandatory. |

The agent never writes or uploads a load script. One reviewed script
(`src/chaosagent/loadtest/scenario.js`) interprets the spec, and PREFLIGHT
refuses to start if the copy installed in the namespace is not the one this
version ships.

## Getting a tighter number

Nothing below the first step can be measured. If the workload scales or breaks
inside it, the report says so and suggests `start-lower`: re-run from a few
users, in smaller steps.

The scale-up point is reported to the nearest step: with steps of 5 users,
"scaled up at about 10 users" means somewhere in the step that ended at 10.
For a tighter number, run a coarse staircase first to find the step where it
scales, then a second test that starts just below it with `step_users: 1` (or
2) and `stop_on_autoscale: true`. Keep `hold_seconds` at or above the
autoscaler's reaction time in both, or the scale-up lands on the next step.

## Known limits

- With `parallelism` above 1 the users are split evenly across runner pods.
  The reported numbers are the planned users of the step, which is what is
  running while every runner is alive — and the test stops the moment one is
  not. A spec with more runner pods than its peak users is refused: a runner
  with no user to run exits at once.
- A profile has at most 60 steps; a staircase that would expand to more is
  refused (use a larger `step_users`).
- k6 exports its metrics through its Prometheus remote-write output, which k6
  marks experimental. If a future k6 drops it, the SLO columns go empty; the
  scaling answer does not depend on it.
- One load test (or experiment) runs per target at a time.
- "Users per replica" is measured on the starting replicas only. It is the
  number to size an HPA from, not a guarantee at every replica count.
