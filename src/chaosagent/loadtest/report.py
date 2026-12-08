"""Build the load-test report: the capacity answer, a per-step table, and fixes.

Pure given the run record: no cluster, no metrics store, and deliberately no
LLM. Every number is read off what the lifecycle sampled, and the suggestion
table is deterministic — a fix appears iff its trigger condition is present in
the data — so two runs of the same test are directly comparable.

The headline numbers, all in simulated users:

  * ``max_sustained_users`` — the highest step that ran to its end with its
    SLO met, below the lowest level at which anything broke.
  * ``users_before_autoscale`` / ``autoscale_trigger_users`` — the last step
    that completed before the workload first scaled up, and the load at the
    moment it did. Autoscalers react with a lag, so the true threshold sits
    between the two.
  * ``breaking_point_users`` — the lowest load at which the SLO (or a
    hypothesis) broke: the step that ended over its SLO, or the load at the
    moment the test was stopped.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

from chaosagent.analyze.report import PhaseStats, Suggestion, _phase_stats
from chaosagent.loadtest.run import (
    LoadTestRun,
    LoadTestState,
    LoadTransition,
    ScaleEvent,
    StopReason,
    slo_violation,
    step_readings,
)
from chaosagent.loadtest.spec import StepWindow
from chaosagent.loadtest.suggest import at_hpa_ceiling, suggest, what_gave

StepStatus = Literal["completed", "interrupted", "not_reached"]


class StepResult(BaseModel):
    """How the workload fared at one level of the profile."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    index: int
    users: int
    hold_seconds: float
    status: StepStatus
    samples: int
    replicas_min: int | None
    replicas_max: int | None
    #: Client-side readings for the step (None when k6 metrics were not
    #: exported, or the step produced none).
    p95_ms: float | None
    error_rate: float | None
    requests_per_second: float | None
    cpu_utilization_peak: float | None
    #: Whether every SLO reading taken in the step was within bounds; None
    #: when there was no SLO or no reading to judge.
    slo_ok: bool | None


class LoadHypothesisVerdict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    baseline: PhaseStats
    during: PhaseStats
    recovery: PhaseStats
    held_under_load: bool


class LoadTestReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    title: str
    target_id: str
    namespace: str
    workload: str
    state: LoadTestState
    #: One sentence answering the capacity question from this run's data.
    answer: str
    stop_reason: StopReason | None
    stop_detail: str | None
    time_to_stop_seconds: float | None
    failure_reason: str | None
    rollback_error: str | None
    peak_planned_users: int
    max_sustained_users: int | None
    users_before_autoscale: int | None
    autoscale_trigger_users: int | None
    breaking_point_users: int | None
    #: Users carried per replica before anything scaled (or at the sustained
    #: maximum when nothing did) — the sizing number for an HPA.
    users_per_replica: float | None
    baseline_replicas: int | None
    peak_replicas: int | None
    final_replicas: int | None
    hpa_min_replicas: int | None
    hpa_max_replicas: int | None
    #: The HPA reported it could not read its metric, so it could not scale.
    hpa_scaling_inactive: bool = False
    metrics_exported: bool
    steps: tuple[StepResult, ...]
    scale_events: tuple[ScaleEvent, ...]
    hypotheses: tuple[LoadHypothesisVerdict, ...]
    suggestions: tuple[Suggestion, ...]
    transitions: tuple[LoadTransition, ...]


def _status(run: LoadTestRun, window: StepWindow) -> StepStatus:
    stopped = run.stopped_elapsed
    if stopped is None or stopped < window.ramp_start:
        return "not_reached"
    if run.stop_reason is StopReason.COMPLETED or stopped >= window.end:
        return "completed"
    return "interrupted"


def _slo_ok(run: LoadTestRun, p95_ms: float | None, error_rate: float | None) -> bool | None:
    """Whether the step, taken as a whole, met the SLO (None: nothing to judge)."""
    slo = run.spec.slo
    if slo is None:
        return None
    judged = (slo.p95_ms is not None and p95_ms is not None) or (
        slo.max_error_rate is not None and error_rate is not None
    )
    if not judged:
        return None
    return slo_violation(slo, p95_ms, error_rate) is None


def _step_result(run: LoadTestRun, window: StepWindow) -> StepResult:
    samples = [sample for sample in run.samples if sample.step == window.index]
    replicas = [sample.replicas for sample in samples]
    rates = [
        sample.requests_per_second
        for sample in samples
        if sample.holding and sample.requests_per_second is not None
    ]
    cpu = [sample.cpu_utilization for sample in samples if sample.cpu_utilization is not None]
    p95_ms, error_rate = step_readings(samples, window.index)
    return StepResult(
        index=window.index,
        users=window.users,
        hold_seconds=window.end - window.hold_start,
        status=_status(run, window),
        samples=len(samples),
        replicas_min=min(replicas) if replicas else None,
        replicas_max=max(replicas) if replicas else None,
        p95_ms=p95_ms,
        error_rate=error_rate,
        requests_per_second=sum(rates) / len(rates) if rates else None,
        cpu_utilization_peak=max(cpu) if cpu else None,
        slo_ok=_slo_ok(run, p95_ms, error_rate),
    )


def _first_scale_up(run: LoadTestRun) -> ScaleEvent | None:
    for event in run.scale_events:
        if event.to_replicas > event.from_replicas:
            return event
    return None


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _never_scaled(run: LoadTestRun) -> str:
    """Why nothing scaled up, as far as this run's data can tell."""
    if run.hpa_max_replicas is None:
        # No HPA was visible; that is not proof none exists (the bounds come
        # from kube-state-metrics), so say only what was observed.
        return "and never scaled up"
    if at_hpa_ceiling(run, run.baseline_replicas):
        return f"already at its autoscaler's maximum of {plural(run.hpa_max_replicas, 'replica')}"
    if run.hpa_scaling_inactive:
        return "and its autoscaler could not act (it cannot read the metric it scales on)"
    return "and its autoscaler did not scale it up"


def _answer(
    run: LoadTestRun,
    *,
    max_sustained: int | None,
    before_autoscale: int | None,
    scale_up: ScaleEvent | None,
    breaking_point: int | None,
    first_step_ended: bool,
) -> str:
    if run.state is LoadTestState.FAILED:
        return f"no answer — the test did not complete: {run.failure_reason}"
    if run.stop_reason is None:
        return "no answer — no load was generated (pre-flight only)"
    replicas = run.baseline_replicas
    on_replicas = f" on {plural(replicas, 'replica')}" if replicas is not None else ""
    first_step = run.spec.profile.expanded()[0].users
    parts: list[str] = []
    if scale_up is not None:
        if before_autoscale is not None:
            parts.append(
                f"{before_autoscale} users ran{on_replicas} before any scaling; the "
                f"workload scaled up at about {scale_up.planned_users} users "
                f"({scale_up.from_replicas} -> {scale_up.to_replicas} replicas)"
            )
        else:
            parts.append(
                f"the workload scaled up at about {scale_up.planned_users} users "
                f"({scale_up.from_replicas} -> {scale_up.to_replicas} replicas), before "
                f"the first step of {first_step} users had completed"
            )
        if breaking_point is not None:
            parts.append(f"{what_gave(run)} then broke at about {breaking_point} users")
        elif run.stop_reason is StopReason.COMPLETED and max_sustained is not None:
            parts.append(f"with autoscaling it held {max_sustained} users")
    elif breaking_point is not None:
        if max_sustained is not None:
            parts.append(
                f"it held {max_sustained} users{on_replicas} and broke at about "
                f"{breaking_point} users, {_never_scaled(run)}"
            )
        elif first_step_ended:
            parts.append(
                f"it broke at about {breaking_point} users{on_replicas}: the first "
                f"step of {first_step} users ran to its end over the SLO, "
                f"{_never_scaled(run)}"
            )
        else:
            parts.append(
                f"it broke at about {breaking_point} users{on_replicas}, before the "
                f"first step of {first_step} users had completed, {_never_scaled(run)}"
            )
    elif max_sustained is not None:
        parts.append(
            f"it held {max_sustained} users{on_replicas} without scaling up and without "
            "a breach; the limit is above that"
        )
        if run.hpa_scaling_inactive:
            parts.append(
                "its autoscaler could not have scaled it (it cannot read the metric it "
                "scales on)"
            )
    else:
        parts.append("no step completed, so no capacity figure could be read")
    sentence = "; ".join(parts)
    return sentence[0].upper() + sentence[1:] + "."


def build_loadtest_report(run: LoadTestRun) -> LoadTestReport:
    """Score a finished load test. Pure: same run, same report."""
    windows = run.spec.profile.windows()
    steps = tuple(_step_result(run, window) for window in windows)
    # A level was held only if its whole step met the SLO, and only below the
    # lowest level that did not: "held 60" must not sit beside "broke at 40".
    # An interrupted step is judged by why the test stopped, not by its last
    # reading, which covers only part of a step.
    completed = [
        (window, step)
        for window, step in zip(windows, steps, strict=True)
        if step.status == "completed"
    ]
    broke_at = [step.users for _, step in completed if step.slo_ok is False]
    if run.breached and run.samples:
        broke_at.append(run.samples[-1].planned_users)
    breaking_point = min(broke_at) if broke_at else None
    held = [
        (window, step)
        for window, step in completed
        if step.slo_ok is not False and (breaking_point is None or step.users < breaking_point)
    ]
    max_sustained = max((step.users for _, step in held), default=None)
    scale_up = _first_scale_up(run)
    before_autoscale: int | None = None
    if scale_up is not None:
        before_autoscale = max(
            (step.users for window, step in completed if window.end <= scale_up.elapsed),
            default=None,
        )
    replicas_seen = [sample.replicas for sample in run.samples]
    peak_replicas = max(replicas_seen) if replicas_seen else run.baseline_replicas
    per_replica: float | None = None
    carried = before_autoscale if scale_up is not None else max_sustained
    if carried is not None and breaking_point is not None and carried >= breaking_point:
        # The level that ran before scaling is one the SLO did not survive.
        carried = max_sustained
    if carried is not None and run.baseline_replicas:
        per_replica = carried / run.baseline_replicas
    time_to_stop = None
    if run.stopped_at is not None and run.breach_detected_at is not None:
        time_to_stop = run.stopped_at - run.breach_detected_at
    verdicts = []
    for hypothesis in run.spec.hypotheses:
        during = _phase_stats(hypothesis.name, run.during_results)
        verdicts.append(
            LoadHypothesisVerdict(
                name=hypothesis.name,
                baseline=_phase_stats(hypothesis.name, run.baseline_results),
                during=during,
                recovery=_phase_stats(hypothesis.name, run.recovery_results),
                held_under_load=during.samples > 0 and during.fraction == 1.0,
            )
        )
    return LoadTestReport(
        run_id=run.run_id,
        title=run.spec.title,
        target_id=run.spec.target_id,
        namespace=run.spec.namespace,
        workload=f"{run.spec.workload.kind}/{run.spec.workload.name}",
        state=run.state,
        answer=_answer(
            run,
            max_sustained=max_sustained,
            before_autoscale=before_autoscale,
            scale_up=scale_up,
            breaking_point=breaking_point,
            first_step_ended=steps[0].status == "completed",
        ),
        stop_reason=run.stop_reason,
        stop_detail=run.stop_detail,
        time_to_stop_seconds=time_to_stop,
        failure_reason=run.failure_reason,
        rollback_error=run.rollback_error,
        peak_planned_users=run.spec.profile.peak_users,
        max_sustained_users=max_sustained,
        users_before_autoscale=before_autoscale,
        autoscale_trigger_users=scale_up.planned_users if scale_up is not None else None,
        breaking_point_users=breaking_point,
        users_per_replica=per_replica,
        baseline_replicas=run.baseline_replicas,
        peak_replicas=peak_replicas,
        final_replicas=run.final_replicas,
        hpa_min_replicas=run.hpa_min_replicas,
        hpa_max_replicas=run.hpa_max_replicas,
        hpa_scaling_inactive=bool(run.hpa_scaling_inactive),
        metrics_exported=run.metrics_exported,
        steps=steps,
        scale_events=tuple(run.scale_events),
        hypotheses=tuple(verdicts),
        suggestions=suggest(
            run,
            max_sustained=max_sustained,
            before_autoscale=before_autoscale,
            scale_up=scale_up,
            breaking_point=breaking_point,
            peak_replicas=peak_replicas,
        ),
        transitions=tuple(run.transitions),
    )

