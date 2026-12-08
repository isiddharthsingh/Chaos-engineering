"""The load-test lifecycle state machine — stop on the deciding tick, always
tear down, and never generate load a gate refused.

Uses the real registry, engine and permission gate; only the cluster, metrics
and clock are faked (see loadtest_rig).
"""

from __future__ import annotations

from chaosagent.domain.policy import PolicyConfig
from chaosagent.loadtest import (
    LoadTestRun,
    LoadTestSpec,
    LoadTestState,
    StopReason,
    run_loadtest_lifecycle,
)
from fakes import FakeLoadExecutor, Journal
from loadtest_rig import HYPOTHESIS_QUERY, LoadMetrics
from loadtest_rig import load_rig as _rig
from loadtest_rig import load_spec as _spec

S = LoadTestState


def _states(run: LoadTestRun) -> list[LoadTestState]:
    return [transition.state for transition in run.transitions]


# -- the full profile ----------------------------------------------------------


def test_a_clean_profile_runs_every_state_and_tears_down() -> None:
    deps, executor, _, gate = _rig(metrics=LoadMetrics(p95_seconds={0: [0.1], 1: [0.2]}))

    run = run_loadtest_lifecycle(_spec(), deps)

    assert _states(run) == [
        S.PLAN,
        S.PREFLIGHT,
        S.BASELINE,
        S.START,
        S.RAMP,
        S.VERIFY,
        S.TEARDOWN,
        S.REPORT,
        S.DONE,
    ]
    assert run.stop_reason is StopReason.COMPLETED
    assert not run.breached
    assert run.failure_reason is None and run.rollback_error is None
    assert [applied.kind for applied in executor.applied] == ["TestRun"]
    assert executor.deleted, "the TestRun must be deleted on every path"
    assert gate.active_binding() is None
    assert run.baseline_replicas == 1 and run.final_replicas == 1
    assert run.cr_name == f"chaosagent-loadtest-{run.run_id}"


def test_every_tick_records_the_planned_users_and_the_step() -> None:
    deps, _, _, _ = _rig()

    run = run_loadtest_lifecycle(_spec(), deps)

    by_elapsed = {sample.elapsed: sample for sample in run.samples}
    assert (by_elapsed[0.0].step, by_elapsed[0.0].planned_users) == (0, 0)
    assert (by_elapsed[5.0].planned_users, by_elapsed[5.0].holding) == (5, False)
    assert (by_elapsed[10.0].planned_users, by_elapsed[10.0].holding) == (10, True)
    assert (by_elapsed[35.0].step, by_elapsed[35.0].planned_users) == (1, 15)
    assert (by_elapsed[60.0].step, by_elapsed[60.0].planned_users) == (1, 20)
    assert run.stopped_elapsed == 60.0


def test_the_k6_queries_are_scoped_to_this_run_and_the_current_step() -> None:
    metrics = LoadMetrics(p95_seconds={0: [0.1], 1: [0.2]})
    deps, _, _, _ = _rig(metrics=metrics)

    run = run_loadtest_lifecycle(_spec(), deps)

    k6_queries = [query for query in metrics.queries if "k6_" in query]
    assert k6_queries and all(f'testid="{run.run_id}"' in query for query in k6_queries)
    assert run.metrics_exported is True
    assert run.samples[1].p95_ms == 100.0
    assert run.samples[-1].p95_ms == 200.0


def test_without_remote_write_no_k6_series_are_read() -> None:
    metrics = LoadMetrics()
    deps, _, _, _ = _rig(metrics=metrics, remote_write=False)

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.state is S.DONE and run.stop_reason is StopReason.COMPLETED
    assert run.metrics_exported is False
    assert not [query for query in metrics.queries if "k6_" in query]
    assert all(sample.p95_ms is None for sample in run.samples)


def test_hpa_bounds_are_recorded_when_visible() -> None:
    deps, _, _, _ = _rig(metrics=LoadMetrics(hpa=(1.0, 4.0)))
    run = run_loadtest_lifecycle(_spec(), deps)
    assert (run.hpa_min_replicas, run.hpa_max_replicas) == (1, 4)


# -- autoscaling ---------------------------------------------------------------


def test_a_replica_rise_is_recorded_as_a_scale_event_with_the_load_at_that_moment() -> None:
    # Preflight reads 1; ticks at t=0..35 read 1; from t=40 the HPA has scaled.
    replicas: list[int | Exception] = [1] * 9 + [2]
    deps, _, _, _ = _rig(replicas=replicas)

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.stop_reason is StopReason.COMPLETED
    (event,) = run.scale_events
    assert (event.from_replicas, event.to_replicas) == (1, 2)
    assert (event.elapsed, event.step, event.planned_users) == (40.0, 1, 20)
    assert run.final_replicas == 2


def test_stop_on_autoscale_ends_the_test_on_the_tick_it_scales() -> None:
    journal: Journal = []
    replicas: list[int | Exception] = [1] * 4 + [2]
    deps, executor, _, gate = _rig(replicas=replicas, journal=journal)

    run = run_loadtest_lifecycle(_spec(stop_on_autoscale=True), deps)

    assert run.stop_reason is StopReason.AUTOSCALED
    assert not run.breached
    assert S.VERIFY in _states(run) and S.ABORT not in _states(run)
    assert run.stopped_elapsed == 15.0
    assert executor.deleted and gate.active_binding() is None
    # Nothing sleeps between the deciding stage read and the delete.
    last_stage = len(journal) - 1 - journal[::-1].index("stage:started")
    assert journal[last_stage + 1] == "delete"


def test_a_scale_down_is_not_an_autoscale_stop() -> None:
    replicas: list[int | Exception] = [3] * 4 + [2]
    deps, _, _, _ = _rig(replicas=replicas)

    run = run_loadtest_lifecycle(_spec(stop_on_autoscale=True), deps)

    assert run.stop_reason is StopReason.COMPLETED
    assert [(e.from_replicas, e.to_replicas) for e in run.scale_events] == [(3, 2)]


# -- SLO breaches --------------------------------------------------------------


def test_an_slo_breach_deletes_the_load_on_the_deciding_tick() -> None:
    journal: Journal = []
    metrics = LoadMetrics(p95_seconds={0: [0.1], 1: [0.3, 0.9, 0.9]})
    deps, executor, _, gate = _rig(metrics=metrics, journal=journal)

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.stop_reason is StopReason.SLO_BREACH and run.breached
    assert _states(run)[-5:] == [S.RAMP, S.ABORT, S.TEARDOWN, S.REPORT, S.DONE]
    # Step 1 begins at t=30: in bounds, then two breaching ticks -> t=40.
    assert run.stopped_elapsed == 40.0
    assert run.breach_detected_at == run.stopped_at
    assert "p95 response time 900ms exceeded the SLO of 500ms at 20 users" in (
        run.stop_detail or ""
    )
    assert executor.deleted and gate.active_binding() is None
    last_stage = len(journal) - 1 - journal[::-1].index("stage:started")
    assert journal[last_stage + 1] == "delete"


def test_a_step_that_ends_over_its_slo_stops_the_test_at_the_next_step() -> None:
    # Seen live: the p95 crept over the bound on a step's last tick only, the
    # two-in-a-row rule never fired, and the test went on to load a workload
    # that had already failed its SLO — then reported that step as "held".
    metrics = LoadMetrics(p95_seconds={0: [0.1, 0.1, 0.2, 0.3, 0.4, 0.6], 1: [0.1]})
    deps, executor, _, _ = _rig(metrics=metrics)

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.stop_reason is StopReason.SLO_BREACH and run.breached
    # Step 0 ends at t=30; the verdict falls on the first tick of step 1.
    assert run.stopped_elapsed == 30.0
    assert run.stop_detail == (
        "p95 response time 600ms exceeded the SLO of 500ms over the whole step at 10 users"
    )
    assert executor.deleted


def test_a_last_step_that_ends_over_its_slo_is_a_breach_not_a_clean_run() -> None:
    metrics = LoadMetrics(p95_seconds={0: [0.1], 1: [0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.7]})
    deps, _, _, _ = _rig(metrics=metrics)

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.stop_reason is StopReason.SLO_BREACH
    assert run.stopped_elapsed == 60.0
    assert "over the whole step at 20 users" in (run.stop_detail or "")


def test_one_bad_tick_is_not_a_breach() -> None:
    metrics = LoadMetrics(p95_seconds={0: [0.1, 0.9, 0.1], 1: [0.1]})
    deps, _, _, _ = _rig(metrics=metrics)

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.stop_reason is StopReason.COMPLETED


def test_a_tick_with_no_reading_neither_counts_nor_resets_a_breach() -> None:
    # breach, no reading, breach -> still two breaching readings in a row.
    metrics = LoadMetrics(p95_seconds={0: [0.9, None, 0.9]})
    deps, _, _, _ = _rig(metrics=metrics)

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.stop_reason is StopReason.SLO_BREACH
    assert run.stopped_elapsed == 10.0


def test_the_error_rate_bound_breaches_too() -> None:
    metrics = LoadMetrics(error_rate={0: [0.0, 0.2, 0.2]})
    deps, _, _, _ = _rig(metrics=metrics)

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.stop_reason is StopReason.SLO_BREACH
    assert "error rate 20.0% exceeded the SLO of 5.0%" in (run.stop_detail or "")


def test_consecutive_breaches_one_stops_on_the_first_bad_tick() -> None:
    metrics = LoadMetrics(p95_seconds={0: [0.9]})
    deps, _, _, _ = _rig(metrics=metrics)

    run = run_loadtest_lifecycle(_spec(slo={"p95_ms": 500, "consecutive_breaches": 1}), deps)

    assert run.stop_reason is StopReason.SLO_BREACH
    assert run.stopped_elapsed == 0.0


def test_k6_stopping_itself_early_is_the_breaking_point() -> None:
    # No metrics exported: the only sign of the breach is k6 aborting on its
    # own thresholds, which the operator reports as an ended stage.
    journal: Journal = []
    executor = FakeLoadExecutor(journal, stages=["started"] * 5 + ["error"])
    deps, _, _, gate = _rig(executor=executor, remote_write=False, journal=journal)

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.stop_reason is StopReason.ENGINE_STOPPED and run.breached
    assert S.ABORT in _states(run) and run.state is S.DONE
    assert "k6 stopped 20s into a 60s profile" in (run.stop_detail or "")
    assert "at 10 users" in (run.stop_detail or "")
    assert executor.deleted and gate.active_binding() is None


def test_a_runner_pod_exiting_early_stops_the_test_though_the_testrun_says_started() -> None:
    # Seen live with parallelism 2: one runner aborted on its own thresholds,
    # the operator kept reporting "started" until the other finished, and the
    # test went on calling 30 running users "60".
    journal: Journal = []
    deps, executor, _, gate = _rig(runner_exits=[(), (), (), (99,)], journal=journal)

    run = run_loadtest_lifecycle(_spec(parallelism=2), deps)

    assert run.stop_reason is StopReason.ENGINE_STOPPED and run.breached
    assert run.stop_detail == (
        "k6 stopped 15s into a 60s profile (1 of 2 runner pods exited) at 10 users"
    )
    assert run.stopped_elapsed == 15.0
    assert executor.deleted and gate.active_binding() is None
    last_stage = len(journal) - 1 - journal[::-1].index("stage:started")
    assert journal[last_stage + 1] == "delete"


def test_runner_pods_exiting_as_the_profile_ends_are_not_early() -> None:
    deps, _, _, _ = _rig(runner_exits=[()] * 11 + [(0, 0)])

    run = run_loadtest_lifecycle(_spec(parallelism=2), deps)

    assert run.stop_reason is StopReason.COMPLETED


def test_an_unreadable_runner_count_fails_the_run_and_still_tears_down() -> None:
    deps, executor, _, gate = _rig(runner_exits=[(), RuntimeError("api server gone")])

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.state is S.FAILED and "api server gone" in (run.failure_reason or "")
    assert executor.deleted and gate.active_binding() is None


def test_k6_finishing_at_the_end_of_the_profile_is_not_early() -> None:
    # k6 starts a moment before we see it, so it also ends a moment early.
    executor = FakeLoadExecutor(stages=["started"] * 12 + ["finished"])
    deps, _, _, _ = _rig(executor=executor)

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.stop_reason is StopReason.COMPLETED


def test_an_early_stop_with_no_slo_is_a_broken_generator_not_a_result() -> None:
    executor = FakeLoadExecutor(stages=["started"] * 3 + ["error"])
    metrics = LoadMetrics(hypothesis=[1.0])
    deps, _, _, gate = _rig(executor=executor, metrics=metrics)
    spec = _spec(
        slo=None,
        hypotheses=[
            {"name": "up", "query": HYPOTHESIS_QUERY, "comparator": ">", "threshold": 0}
        ],
    )

    run = run_loadtest_lifecycle(spec, deps)

    assert run.state is S.FAILED
    assert "no SLO declared" in (run.failure_reason or "")
    assert executor.deleted and gate.active_binding() is None


# -- hypotheses ----------------------------------------------------------------


def _hypothesis_spec(**overrides: object) -> LoadTestSpec:
    return _spec(
        hypotheses=[
            {
                "name": "up",
                "query": HYPOTHESIS_QUERY,
                "comparator": ">",
                "threshold": 0,
                "consecutive_breaches": 2,
            }
        ],
        **overrides,
    )


def test_a_broken_baseline_refuses_to_apply_any_load() -> None:
    deps, executor, _, gate = _rig(metrics=LoadMetrics(hypothesis=[0.0]))

    run = run_loadtest_lifecycle(_hypothesis_spec(), deps)

    assert run.state is S.FAILED and run.failed_from is S.BASELINE
    assert "steady state not met; refusing to apply load" in (run.failure_reason or "")
    assert not executor.applied
    assert gate.active_binding() is None


def test_a_hypothesis_breach_under_load_stops_the_test() -> None:
    # Baseline: t=0,5,10 hold. Ramp: holds twice, then breaks twice.
    metrics = LoadMetrics(hypothesis=[1.0, 1.0, 1.0, 1.0, 1.0, 0.0, 0.0])
    deps, executor, _, _ = _rig(metrics=metrics)

    run = run_loadtest_lifecycle(_hypothesis_spec(), deps)

    assert run.stop_reason is StopReason.HYPOTHESIS_BREACH and run.breached
    assert "steady-state hypothesis 'up' breached" in (run.stop_detail or "")
    assert run.stopped_elapsed == 15.0
    assert executor.deleted
    assert run.baseline_results and run.during_results and run.recovery_results


# -- pre-flight refusals: no load is ever generated ----------------------------


def test_an_unregistered_target_is_refused() -> None:
    deps, executor, _, _ = _rig(registered=False)
    run = run_loadtest_lifecycle(_spec(), deps)
    assert run.state is S.FAILED and run.failed_from is S.PREFLIGHT
    assert "not registered" in (run.failure_reason or "")
    assert not executor.dry_runs and not executor.applied


def test_a_namespace_that_has_not_opted_in_is_refused_by_the_engine() -> None:
    deps, executor, _, _ = _rig(chaos_enabled=False)
    run = run_loadtest_lifecycle(_spec(), deps)
    assert run.state is S.FAILED
    assert run.preflight is not None and not run.preflight.allowed
    assert "policy pre-flight denied" in (run.failure_reason or "")
    assert not executor.dry_runs and not executor.applied


def test_a_running_experiment_blocks_a_load_test() -> None:
    deps, executor, _, _ = _rig(concurrent=1)
    run = run_loadtest_lifecycle(_spec(), deps)
    assert run.state is S.FAILED
    assert "single-experiment" in (run.failure_reason or "")
    assert not executor.applied


def test_an_active_incident_blocks_a_load_test() -> None:
    deps, executor, _, _ = _rig(incident=True)
    run = run_loadtest_lifecycle(_spec(), deps)
    assert run.state is S.FAILED
    assert "incident-freeze" in (run.failure_reason or "")
    assert not executor.applied


def test_a_profile_over_the_load_cap_is_refused() -> None:
    deps, executor, _, _ = _rig(config=PolicyConfig(max_load_users=15))
    run = run_loadtest_lifecycle(_spec(), deps)
    assert run.state is S.FAILED
    assert "load-cap" in (run.failure_reason or "")
    assert "over the cap of 15" in (run.failure_reason or "")
    assert not executor.applied


def test_a_failing_probe_fails_closed() -> None:
    deps, executor, _, _ = _rig()
    deps.namespace_chaos_enabled = lambda namespace: (_ for _ in ()).throw(
        RuntimeError("api unreachable")
    )
    run = run_loadtest_lifecycle(_spec(), deps)
    assert run.state is S.FAILED
    assert "failing closed" in (run.failure_reason or "")
    assert not executor.applied


def test_a_missing_scenario_script_names_the_fix() -> None:
    deps, executor, _, gate = _rig(installed=None)
    run = run_loadtest_lifecycle(_spec(), deps)
    assert run.state is S.FAILED and run.failed_from is S.PREFLIGHT
    assert "chaosagent loadtest-script --namespace boutique | kubectl apply -f -" in (
        run.failure_reason or ""
    )
    assert not executor.dry_runs and not executor.applied
    assert gate.active_binding() is None


def test_a_stale_scenario_script_is_refused() -> None:
    # The agent must only ever run the script it ships: an edited or outdated
    # ConfigMap is not what the spec was validated against.
    deps, executor, _, _ = _rig(installed="export default function () { /* edited */ }")
    run = run_loadtest_lifecycle(_spec(), deps)
    assert run.state is S.FAILED
    assert "does not hold the scenario script this chaosagent version ships" in (
        run.failure_reason or ""
    )
    assert not executor.applied


def test_an_unreadable_scenario_script_fails_closed() -> None:
    deps, executor, _, _ = _rig(installed=RuntimeError("forbidden"))
    run = run_loadtest_lifecycle(_spec(), deps)
    assert run.state is S.FAILED and "failing closed" in (run.failure_reason or "")
    assert not executor.applied


def test_an_admission_denial_at_dry_run_generates_no_load() -> None:
    journal: Journal = []
    executor = FakeLoadExecutor(journal, deny_dry_run="[load-cap] parallelism 4 exceeds 2")
    deps, _, _, gate = _rig(executor=executor, journal=journal)

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.state is S.FAILED and run.failed_from is S.PREFLIGHT
    assert (run.failure_reason or "").startswith("server-side dry-run denied")
    assert "apply" not in journal
    assert gate.active_binding() is None


def test_dry_run_only_stops_after_both_gates_pass() -> None:
    journal: Journal = []
    deps, executor, _, gate = _rig(journal=journal)

    run = run_loadtest_lifecycle(_spec(), deps, dry_run_only=True)

    assert _states(run) == [S.PLAN, S.PREFLIGHT, S.DONE]
    assert len(executor.dry_runs) == 1 and not executor.applied
    assert run.stop_reason is None
    assert gate.active_binding() is None


def test_unreadable_replicas_fail_before_any_load() -> None:
    deps, executor, _, _ = _rig(replicas=[RuntimeError("scale subresource forbidden")])
    run = run_loadtest_lifecycle(_spec(), deps)
    assert run.state is S.FAILED
    assert "could not read the current replica count" in (run.failure_reason or "")
    assert not executor.applied
