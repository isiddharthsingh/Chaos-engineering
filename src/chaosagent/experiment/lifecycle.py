"""The lifecycle state machine that runs one experiment with no human in the loop.

Safety shape:
  * PREFLIGHT re-derives the ProposedAction from the registry and live probes,
    then runs the deterministic engine AND a server-side dry-run (Kyverno) —
    a denial at either layer means the executor never applies anything.
  * A breach in OBSERVE triggers the abort delete on the same tick, before any
    sleep. The whole machine is synchronous and beneath the LLM.
  * ROLLBACK always runs (idempotent delete + unbind), so no path leaves a CR
    or an active write binding behind — including an interrupt (Ctrl-C or
    SIGTERM) while a fault is live.
  * "Admitted" is not "took effect": before the rollback delete, the engine's
    own status is read, and a run whose fault or load never happened ends
    FAILED instead of being scored as a resilience result.
"""

from __future__ import annotations

import secrets
from typing import Any

from chaosagent.agents.permission import ActionBinding
from chaosagent.clock import Clock
from chaosagent.domain.actions import ProposedAction
from chaosagent.domain.enums import ActionType, TargetKind
from chaosagent.execute import AppliedExperiment, ExecutionDenied
from chaosagent.experiment.run import (
    ExperimentRun,
    ExperimentState,
    LifecycleDeps,
    StateTransition,
)
from chaosagent.experiment.spec import ExperimentSpec
from chaosagent.faults import compose_for_target
from chaosagent.load import compose_testrun
from chaosagent.observe import HypothesisResult, observe_until, sample_window
from chaosagent.registry import TargetNotFoundError
from chaosagent.resolve import resolve_action

#: How long a delete may take to complete (finalizers) before it is reported
#: as stuck, on the path that has no recovery window to wait through.
_DELETE_GRACE_SECONDS = 30.0


def _enter(run: ExperimentRun, state: ExperimentState, clock: Clock) -> None:
    run.state = state
    run.transitions.append(StateTransition(state=state, at=clock.now()))


def _fail(run: ExperimentRun, clock: Clock, reason: str) -> ExperimentRun:
    run.failure_reason = reason
    _enter(run, ExperimentState.FAILED, clock)
    run.completed_at = clock.now()
    return run


def _safe_delete(deps: LifecycleDeps, applied: AppliedExperiment, run: ExperimentRun) -> None:
    """Best-effort teardown that never raises. Moving toward safety must not be
    blockable; a failed delete is recorded (the fault still self-reverts on its
    own duration), and ROLLBACK retries the delete idempotently."""
    try:
        deps.executor.delete(applied)
    except Exception as exc:  # noqa: BLE001 — teardown must swallow everything
        # Appended, never overwritten: teardown deletes two CRs (fault + load)
        # and a failed fault delete must not be masked by a later load failure.
        _note(run, f"delete of {applied.name!r} failed: {exc}")


def _note(run: ExperimentRun, message: str) -> None:
    run.rollback_error = f"{run.rollback_error}; {message}" if run.rollback_error else message


def _never_took_effect(
    deps: LifecycleDeps, applied: AppliedExperiment, what: str
) -> str | None:
    """Why ``applied`` never took effect according to its engine, or None if
    it did, the engine cannot say, or no probe is wired. Must be called before
    the resource is deleted."""
    if deps.injection_status is None:
        return None
    try:
        status = deps.injection_status(applied)
    except Exception:  # noqa: BLE001 — an unanswerable probe is "unknown", not a verdict
        return None
    if status.injected is not False:
        return None
    return (
        f"the {what} was admitted but never took effect: {applied.kind} "
        f"{applied.name!r}: {status.detail or 'the engine reports it was never injected'}"
    )


def _confirm_deleted(
    deps: LifecycleDeps,
    applied: AppliedExperiment,
    run: ExperimentRun,
    *,
    grace_seconds: float = 0.0,
    interval_seconds: float = 1.0,
) -> None:
    """Record a delete that was accepted but has not completed. A finalizer
    needs a moment to run, so a caller that has not already waited (the
    recovery window does) passes ``grace_seconds`` to poll for that long."""
    if deps.still_exists is None:
        return
    deadline = deps.clock.now() + grace_seconds
    while True:
        try:
            lingering = deps.still_exists(applied)
        except Exception as exc:  # noqa: BLE001 — teardown bookkeeping must never raise
            _note(run, f"could not confirm {applied.kind} {applied.name!r} was removed: {exc}")
            return
        if not lingering:
            return
        remaining = deadline - deps.clock.now()
        if remaining <= 0:
            break
        deps.clock.sleep(min(interval_seconds, remaining))
    _note(
        run,
        f"{applied.kind} {applied.name!r} still exists after its delete was accepted "
        "(a stuck finalizer?); it will block later experiments in "
        f"{applied.namespace!r} until it is removed",
    )


def _describe_breach(spec: ExperimentSpec, breach: HypothesisResult) -> str:
    hypothesis = next(h for h in spec.hypotheses if h.name == breach.hypothesis_name)
    observed = "no data" if breach.value is None else f"value {breach.value}"
    return (
        f"steady-state hypothesis {breach.hypothesis_name!r} breached: {observed} "
        f"failed `{hypothesis.query} {hypothesis.comparator.value} {hypothesis.threshold}`"
    )


def run_lifecycle(
    spec: ExperimentSpec, deps: LifecycleDeps, *, dry_run_only: bool = False
) -> ExperimentRun:
    """Run one experiment through the full state machine and return its record.

    Never raises for policy or steady-state refusals — those end in FAILED with
    the reason recorded, because a refusal is a *result*, not an error.
    """
    clock = deps.clock
    run = ExperimentRun(run_id=secrets.token_hex(6), spec=spec)
    _enter(run, ExperimentState.PLAN, clock)

    # -- PREFLIGHT: registry -> engine -> bind -> server-side dry-run ----------
    _enter(run, ExperimentState.PREFLIGHT, clock)
    try:
        target = deps.registry.get(spec.target_id)
    except TargetNotFoundError:
        return _fail(
            run, clock, f"target {spec.target_id!r} is not registered; cannot verify scope"
        )
    if target.kind is TargetKind.VM_GROUP and spec.load is not None:
        # k6 load addresses Services in the namespace; a VM group's namespace
        # holds PhysicalMachine objects, not the workload being loaded.
        return _fail(
            run,
            clock,
            f"target {target.id!r} is a VM group; load during a fault runs on "
            "Kubernetes targets only — remove spec.load",
        )
    try:
        chaos_enabled = deps.namespace_chaos_enabled(spec.namespace)
        # Counting experiments lists chaos CRs as the experimenter SA, whose
        # RBAC only exists in opted-in namespaces — skip it where chaos is off
        # (the engine denies those regardless, with the right rule id).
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
        action_type=ActionType.INJECT_FAULT,
        target_id=spec.target_id,
        environment=target.environment,
        namespace=spec.namespace,
        namespace_chaos_enabled=chaos_enabled,
        fault=spec.fault,
        ttl_seconds=spec.ttl_seconds,
        concurrent_experiments=concurrent,
        incident_active=incident,
    )
    action = resolve_action(action, target)
    decision = deps.engine.evaluate(action)
    run.preflight = decision
    if not decision.allowed:
        return _fail(run, clock, f"policy pre-flight denied: {decision.reason()}")
    try:
        # The registered target decides pods or machines: a Kubernetes target
        # gets a pod fault, a VM group a PhysicalMachineChaos — same spec.
        cr = compose_for_target(
            spec.fault,
            target_kind=target.kind,
            namespace=spec.namespace,
            container_names=spec.fault.container_names,
        )
    except ValueError as exc:  # includes UnsupportedFaultError
        return _fail(run, clock, str(exc))
    # Compose (and later dry-run) the load alongside the fault, so a run doomed
    # by an inadmissible or misconfigured load is refused BEFORE any injection.
    load_cr: dict[str, Any] | None = None
    if spec.load is not None:
        load_cr = compose_testrun(
            spec.load, namespace=spec.namespace, runner_image=deps.k6_image
        )
        if deps.configmap_exists is not None:
            try:
                script_exists = deps.configmap_exists(
                    spec.namespace, spec.load.script_configmap
                )
            except Exception as exc:
                return _fail(
                    run,
                    clock,
                    f"pre-flight probe failed for ConfigMap "
                    f"{spec.load.script_configmap!r}: {exc} (failing closed)",
                )
            if not script_exists:
                return _fail(
                    run,
                    clock,
                    f"k6 script ConfigMap {spec.load.script_configmap!r} not found in "
                    f"namespace {spec.namespace!r}; the TestRun would be admitted but "
                    "start no load (the ConfigMap must pre-exist)",
                )
    run.cr_name = str(cr["metadata"]["name"])
    run.cr_namespace = spec.namespace
    binding = deps.gate.bind(action, decision)
    try:
        deps.executor.dry_run(cr, binding)
        if load_cr is not None:
            deps.executor.dry_run(load_cr, binding)
    except ExecutionDenied as exc:
        deps.gate.unbind(binding)
        return _fail(run, clock, f"server-side dry-run denied: {exc}")
    except Exception as exc:
        # Fail closed like every sibling step (and the capacity twin): a
        # connection error mid-dry-run must end in a FAILED report with the
        # binding released, not a raw traceback with the write slot still held.
        deps.gate.unbind(binding)
        return _fail(run, clock, f"server-side dry-run failed: {exc} (failing closed)")
    if dry_run_only:
        deps.gate.unbind(binding)
        _enter(run, ExperimentState.DONE, clock)
        run.completed_at = clock.now()
        return run

    live: list[AppliedExperiment] = []
    try:
        return _execute(spec, deps, run, binding, cr, load_cr, live)
    except BaseException as exc:
        # Ctrl-C, SIGTERM or an unexpected error with a fault live: remove what
        # was applied and release the write slot before the interrupt carries on.
        for applied in live:
            _safe_delete(deps, applied, run)
        deps.gate.unbind(binding)
        if run.rollback_error:
            # The run record dies with this frame; whoever catches the
            # interrupt must still be able to say the teardown did not land.
            exc.add_note(run.rollback_error)
        raise


def _execute(
    spec: ExperimentSpec,
    deps: LifecycleDeps,
    run: ExperimentRun,
    binding: ActionBinding,
    cr: dict[str, Any],
    load_cr: dict[str, Any] | None,
    live: list[AppliedExperiment],
) -> ExperimentRun:
    """BASELINE onward. Everything applied is appended to ``live`` the moment
    it exists, so the caller can tear it down if this is interrupted."""
    clock = deps.clock

    # -- BASELINE: the steady state must hold before we may inject -------------
    _enter(run, ExperimentState.BASELINE, clock)
    try:
        baseline = observe_until(
            spec.hypotheses,
            deps.metrics,
            clock,
            deadline=clock.now() + spec.baseline_seconds,
            interval_seconds=spec.observe_interval_seconds,
        )
    except Exception as exc:
        # Nothing injected yet; just release the binding and report the failure.
        deps.gate.unbind(binding)
        return _fail(run, clock, f"baseline observation failed: {exc}")
    run.baseline_results = list(baseline.results)
    if baseline.breached and baseline.breach is not None:
        deps.gate.unbind(binding)
        return _fail(
            run,
            clock,
            "steady state not met; refusing to inject "
            f"({_describe_breach(spec, baseline.breach)})",
        )

    # -- INJECT -----------------------------------------------------------------
    _enter(run, ExperimentState.INJECT, clock)
    try:
        applied = deps.executor.apply(cr, binding)
    except Exception as exc:
        deps.gate.unbind(binding)
        return _fail(run, clock, f"inject failed: {exc}")
    live.append(applied)
    run.injected_at = applied.applied_at

    # Load rides the SAME policy-approved binding as the fault (the gate is
    # single-slot by design); it is applied after the fault and torn down with it.
    applied_load: AppliedExperiment | None = None
    if load_cr is not None:
        try:
            applied_load = deps.executor.apply(load_cr, binding)
        except Exception as exc:
            _safe_delete(deps, applied, run)
            deps.gate.unbind(binding)
            return _fail(run, clock, f"load apply failed; deleted the fault CR: {exc}")
        live.append(applied_load)

    # -- OBSERVE: poll until the fault's duration elapses or the SLO breaks ----
    _enter(run, ExperimentState.OBSERVE, clock)
    try:
        outcome = observe_until(
            spec.hypotheses,
            deps.metrics,
            clock,
            deadline=run.injected_at + spec.fault.duration_seconds,
            interval_seconds=spec.observe_interval_seconds,
        )
    except Exception as exc:
        # Blind with a live fault is not a state we stay in: tear down, fail.
        _safe_delete(deps, applied, run)
        if applied_load is not None:
            _safe_delete(deps, applied_load, run)
        deps.gate.unbind(binding)
        return _fail(
            run, clock, f"observation failed with the fault live; deleted CR: {exc}"
        )
    run.during_results = list(outcome.results)

    never_happened: str | None = None
    if outcome.breached and outcome.breach is not None:
        # AUTO-ABORT: the deletes happen on the breaching tick, before any
        # sleep or bookkeeping. This path is deterministic and beneath the LLM.
        _safe_delete(deps, applied, run)
        if applied_load is not None:
            _safe_delete(deps, applied_load, run)
        run.breach_detected_at = outcome.breach.at
        run.aborted_at = clock.now()
        run.abort_reason = _describe_breach(spec, outcome.breach)
        _enter(run, ExperimentState.ABORT, clock)
    else:
        # The hypotheses held for the whole window — but only a fault (and
        # load) that actually happened makes that a result. Ask the engines
        # now, while the resources still exist to be asked about.
        never_happened = _never_took_effect(deps, applied, "fault")
        if never_happened is None and applied_load is not None:
            never_happened = _never_took_effect(deps, applied_load, "load")
        _enter(run, ExperimentState.VERIFY, clock)

    # -- ROLLBACK: idempotent delete, release the write slot, watch recovery ---
    # Every teardown step is best-effort and the binding is always released, so
    # no path leaves a CR live *and* a write binding held.
    _enter(run, ExperimentState.ROLLBACK, clock)
    _safe_delete(deps, applied, run)
    if applied_load is not None:
        _safe_delete(deps, applied_load, run)
    deps.gate.unbind(binding)
    if never_happened is not None:
        # No recovery window follows (there is nothing to recover from), so
        # give the finalizers their moment here before calling a delete stuck.
        run.no_effect_reason = never_happened
        for resource in (applied, applied_load):
            if resource is not None:
                _confirm_deleted(
                    deps,
                    resource,
                    run,
                    grace_seconds=_DELETE_GRACE_SECONDS,
                    interval_seconds=spec.observe_interval_seconds,
                )
        return _fail(
            run,
            clock,
            f"{never_happened}. The steady state held because nothing was done to it; "
            "this run says nothing about resilience",
        )
    try:
        run.recovery_results = list(
            sample_window(
                spec.hypotheses,
                deps.metrics,
                clock,
                deadline=clock.now() + spec.recovery_seconds,
                interval_seconds=spec.observe_interval_seconds,
            )
        )
    except Exception as exc:
        # The experiment already ran and rolled back; losing recovery samples
        # must not discard the whole run — record it and still report.
        _note(run, f"recovery sampling failed: {exc}")
    # The recovery window has given finalizers time to run; anything still
    # present now is stuck.
    _confirm_deleted(deps, applied, run)
    if applied_load is not None:
        _confirm_deleted(deps, applied_load, run)

    _enter(run, ExperimentState.REPORT, clock)
    _enter(run, ExperimentState.DONE, clock)
    run.completed_at = clock.now()
    return run
