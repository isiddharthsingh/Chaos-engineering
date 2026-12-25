"""The load-test lifecycle — ramp simulated users until something gives.

Safety shape (the load analogue of the experiment lifecycle):
  * PREFLIGHT re-derives the ProposedAction from the registry and live probes,
    then runs the deterministic engine (``apply_load``: opted-in namespace,
    bounded TTL, one experiment at a time, incident freeze, ``load-cap``) AND a
    server-side dry-run of the TestRun — a denial at either layer means no load
    is ever generated.
  * The load is self-bounding: the profile is finite, and k6 enforces the SLO
    thresholds itself, so it stops even if this process dies.
  * A breach during RAMP deletes the TestRun on the same tick, before any
    sleep. The whole machine is synchronous and beneath the LLM.
  * TEARDOWN always runs (idempotent delete + unbind), so no path leaves load
    running *and* a write binding held — including an interrupt (Ctrl-C or
    SIGTERM) in the middle of a ramp.

What it measures on every tick is what answers the question: the planned
number of users, the workload's replica count (a rise is autoscaling), the
client-side SLO, and any extra hypotheses.
"""

from __future__ import annotations

from typing import Any

from chaosagent.agents.permission import ActionBinding
from chaosagent.clock import Clock
from chaosagent.domain.actions import ProposedAction
from chaosagent.domain.enums import ActionType, TargetKind
from chaosagent.execute import AppliedExperiment, ExecutionDenied
from chaosagent.loadtest.ramp import (
    await_start,
    describe_hypothesis_breach,
    number,
    ramp,
)
from chaosagent.loadtest.run import (
    LoadTestDeps,
    LoadTestRun,
    LoadTestState,
    LoadTransition,
    StopReason,
)
from chaosagent.loadtest.scenario import (
    SCENARIO_CONFIGMAP,
    compose_loadtest_run,
    new_test_id,
    scenario_script,
)
from chaosagent.loadtest.signals import advisory, hpa_bound_query, hpa_inactive_query
from chaosagent.loadtest.spec import LoadTestSpec
from chaosagent.observe import observe_until, sample_window
from chaosagent.registry import TargetNotFoundError
from chaosagent.resolve import resolve_action


def _enter(run: LoadTestRun, state: LoadTestState, clock: Clock) -> None:
    run.state = state
    run.transitions.append(LoadTransition(state=state, at=clock.now()))


def _fail(run: LoadTestRun, clock: Clock, reason: str) -> LoadTestRun:
    run.failure_reason = reason
    _enter(run, LoadTestState.FAILED, clock)
    run.completed_at = clock.now()
    return run


def _safe_delete(deps: LoadTestDeps, applied: AppliedExperiment, run: LoadTestRun) -> None:
    """Best-effort teardown that never raises. Moving toward safety must not be
    blockable; a failed delete is recorded and TEARDOWN retries it."""
    try:
        deps.executor.delete(applied)
    except Exception as exc:  # noqa: BLE001 — teardown must swallow everything
        message = f"delete of {applied.name!r} failed: {exc}"
        run.rollback_error = (
            f"{run.rollback_error}; {message}" if run.rollback_error else message
        )


def run_loadtest_lifecycle(
    spec: LoadTestSpec, deps: LoadTestDeps, *, dry_run_only: bool = False
) -> LoadTestRun:
    """Run one load test through the full state machine and return its record.

    Never raises for policy or steady-state refusals — those end in FAILED with
    the reason recorded, because a refusal is a *result*, not an error.
    """
    clock = deps.clock
    test_id = new_test_id()
    run = LoadTestRun(run_id=test_id, spec=spec, metrics_exported=bool(deps.remote_write_url))
    _enter(run, LoadTestState.PLAN, clock)

    # -- PREFLIGHT: registry -> probes -> engine -> bind -> server-side dry-run
    _enter(run, LoadTestState.PREFLIGHT, clock)
    try:
        target = deps.registry.get(spec.target_id)
    except TargetNotFoundError:
        return _fail(
            run, clock, f"target {spec.target_id!r} is not registered; cannot verify scope"
        )
    if target.kind is not TargetKind.KUBERNETES:
        return _fail(
            run,
            clock,
            f"target {target.id!r} is a {target.kind.value} target; load tests run on "
            "Kubernetes targets only",
        )
    try:
        chaos_enabled = deps.namespace_chaos_enabled(spec.namespace)
        # Counting lists CRs as the experimenter SA, whose RBAC only exists in
        # opted-in namespaces — skip it where chaos is off (the engine denies
        # those regardless, with the right rule id).
        concurrent = deps.concurrent_experiments(spec.namespace) if chaos_enabled else 0
        incident = bool(deps.incident_active(spec.namespace)) if deps.incident_active else False
    except Exception as exc:
        return _fail(
            run,
            clock,
            f"pre-flight probe failed for namespace {spec.namespace!r}: {exc} "
            "(failing closed)",
        )
    action = ProposedAction(
        action_type=ActionType.APPLY_LOAD,
        target_id=spec.target_id,
        environment=target.environment,
        namespace=spec.namespace,
        namespace_chaos_enabled=chaos_enabled,
        workload=spec.workload,
        load=spec.shape(),
        ttl_seconds=spec.ttl_seconds,
        concurrent_experiments=concurrent,
        incident_active=incident,
    )
    action = resolve_action(action, target)
    decision = deps.engine.evaluate(action)
    run.preflight = decision
    if not decision.allowed:
        return _fail(run, clock, f"policy pre-flight denied: {decision.reason()}")

    if deps.installed_script is not None:
        try:
            installed = deps.installed_script(spec.namespace)
        except Exception as exc:
            return _fail(
                run,
                clock,
                f"pre-flight probe failed for ConfigMap {SCENARIO_CONFIGMAP!r}: {exc} "
                "(failing closed)",
            )
        if installed is None:
            return _fail(
                run,
                clock,
                f"the k6 scenario script is not installed: ConfigMap "
                f"{SCENARIO_CONFIGMAP!r} not found in namespace {spec.namespace!r}. "
                f"Install it with: chaosagent loadtest-script --namespace "
                f"{spec.namespace} | kubectl apply -f -",
            )
        if installed != scenario_script():
            return _fail(
                run,
                clock,
                f"ConfigMap {SCENARIO_CONFIGMAP!r} in namespace {spec.namespace!r} does "
                "not hold the scenario script this chaosagent version ships; reinstall "
                f"it with: chaosagent loadtest-script --namespace {spec.namespace} | "
                "kubectl apply -f -",
            )
    try:
        run.baseline_replicas = deps.read_replicas(spec.workload, spec.namespace)
    except Exception as exc:
        return _fail(
            run,
            clock,
            f"could not read the current replica count of "
            f"{spec.workload.kind}/{spec.workload.name}: {exc}",
        )
    hpa_min = number(advisory(deps.metrics, hpa_bound_query(spec.namespace, spec.workload, "min")))
    hpa_max = number(advisory(deps.metrics, hpa_bound_query(spec.namespace, spec.workload, "max")))
    run.hpa_min_replicas = None if hpa_min is None else int(hpa_min)
    run.hpa_max_replicas = None if hpa_max is None else int(hpa_max)

    test_run = compose_loadtest_run(
        spec,
        test_id=test_id,
        remote_write_url=deps.remote_write_url,
        runner_image=deps.runner_image,
    )
    run.cr_name = str(test_run["metadata"]["name"])
    binding = deps.gate.bind(action, decision)
    try:
        deps.executor.dry_run(test_run, binding)
    except ExecutionDenied as exc:
        deps.gate.unbind(binding)
        return _fail(run, clock, f"server-side dry-run denied: {exc}")
    except Exception as exc:
        deps.gate.unbind(binding)
        return _fail(run, clock, f"server-side dry-run failed: {exc} (failing closed)")
    if dry_run_only:
        deps.gate.unbind(binding)
        _enter(run, LoadTestState.DONE, clock)
        run.completed_at = clock.now()
        return run

    live: list[AppliedExperiment] = []
    try:
        return _execute(spec, deps, run, binding, test_run, test_id, live)
    except BaseException as exc:
        # Ctrl-C, SIGTERM or an unexpected error with load running: delete the
        # TestRun and release the write slot before the interrupt carries on.
        for applied in live:
            _safe_delete(deps, applied, run)
        deps.gate.unbind(binding)
        if run.rollback_error:
            # The run record dies with this frame; whoever catches the
            # interrupt must still be able to say the teardown did not land.
            exc.add_note(run.rollback_error)
        raise


def _execute(
    spec: LoadTestSpec,
    deps: LoadTestDeps,
    run: LoadTestRun,
    binding: ActionBinding,
    test_run: dict[str, Any],
    test_id: str,
    live: list[AppliedExperiment],
) -> LoadTestRun:
    """BASELINE onward. The TestRun is appended to ``live`` the moment it
    exists, so the caller can tear it down if this is interrupted."""
    clock = deps.clock

    # -- BASELINE: the hypotheses must hold with no load before we add any -----
    _enter(run, LoadTestState.BASELINE, clock)
    if spec.hypotheses:
        try:
            baseline = observe_until(
                spec.hypotheses,
                deps.metrics,
                clock,
                deadline=clock.now() + spec.baseline_seconds,
                interval_seconds=spec.observe_interval_seconds,
            )
        except Exception as exc:
            deps.gate.unbind(binding)
            return _fail(run, clock, f"baseline observation failed: {exc}")
        run.baseline_results = list(baseline.results)
        if baseline.breached and baseline.breach is not None:
            deps.gate.unbind(binding)
            return _fail(
                run,
                clock,
                "steady state not met; refusing to apply load "
                f"({describe_hypothesis_breach(spec, baseline.breach)})",
            )

    # -- START: apply the TestRun and wait for k6 to begin ---------------------
    _enter(run, LoadTestState.START, clock)
    try:
        applied = deps.executor.apply(test_run, binding)
    except Exception as exc:
        deps.gate.unbind(binding)
        return _fail(run, clock, f"load apply failed: {exc}")
    live.append(applied)
    try:
        started_at, never_started = await_start(spec, deps, applied)
    except Exception as exc:
        _safe_delete(deps, applied, run)
        deps.gate.unbind(binding)
        return _fail(
            run, clock, f"could not watch the load generator start; deleted TestRun: {exc}"
        )
    if started_at is None:
        _safe_delete(deps, applied, run)
        deps.gate.unbind(binding)
        return _fail(run, clock, never_started or "the load generator did not start")
    run.started_at = started_at

    # -- RAMP: tick until the profile ends or something gives ------------------
    _enter(run, LoadTestState.RAMP, clock)
    try:
        outcome = ramp(spec, deps, run, applied, test_id)
    except Exception as exc:
        # Blind with load running is not a state we stay in: tear down, fail.
        _safe_delete(deps, applied, run)
        deps.gate.unbind(binding)
        return _fail(
            run, clock, f"observation failed with load running; deleted TestRun: {exc}"
        )
    # The delete happens on the deciding tick, before any sleep or bookkeeping.
    _safe_delete(deps, applied, run)
    run.stopped_at = clock.now()
    run.stop_reason = outcome.reason
    run.stop_detail = outcome.detail
    run.breach_detected_at = outcome.breach_at
    if run.hpa_max_replicas is not None:
        # Read once the load has run (a new HPA is briefly inactive before its
        # first metrics sync) and after the delete, so it cannot delay it.
        inactive = number(
            advisory(deps.metrics, hpa_inactive_query(spec.namespace, spec.workload))
        )
        run.hpa_scaling_inactive = None if inactive is None else inactive >= 1
    if outcome.reason is StopReason.ENGINE_STOPPED and (
        outcome.generator_failure is not None or spec.slo is None
    ):
        # k6 stops itself for one reason — a threshold, which is the SLO. A
        # runner that crashed or was removed, or any early stop with no SLO
        # declared, is a broken load generator, not a measured limit: the
        # level it died at must not be reported as the workload's.
        why = outcome.generator_failure or (
            "with no SLO declared k6 had no reason to stop itself (check the runner pods)"
        )
        deps.gate.unbind(binding)
        return _fail(
            run,
            clock,
            f"{outcome.detail}; {why}. That is the load generator failing, not the "
            "workload reaching a limit, so this run gives no capacity figure",
        )
    _enter(run, LoadTestState.ABORT if outcome.reason.is_breach else LoadTestState.VERIFY, clock)

    # -- TEARDOWN: idempotent delete, release the write slot, watch recovery ---
    _enter(run, LoadTestState.TEARDOWN, clock)
    _safe_delete(deps, applied, run)
    deps.gate.unbind(binding)
    try:
        if spec.hypotheses:
            run.recovery_results = list(
                sample_window(
                    spec.hypotheses,
                    deps.metrics,
                    clock,
                    deadline=clock.now() + spec.recovery_seconds,
                    interval_seconds=spec.observe_interval_seconds,
                )
            )
        elif spec.recovery_seconds > 0:
            clock.sleep(spec.recovery_seconds)
        run.final_replicas = deps.read_replicas(spec.workload, spec.namespace)
    except Exception as exc:
        # The test already ran and the load is gone; losing the recovery
        # readings must not discard the result.
        note = f"recovery sampling failed: {exc}"
        run.rollback_error = f"{run.rollback_error}; {note}" if run.rollback_error else note

    _enter(run, LoadTestState.REPORT, clock)
    _enter(run, LoadTestState.DONE, clock)
    run.completed_at = clock.now()
    return run
