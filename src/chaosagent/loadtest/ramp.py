"""The ramp — what a load test observes on every tick, and when it stops.

Two loops, both on the injected clock: :func:`await_start` waits for k6 to
begin generating load, and :func:`ramp` then samples once per interval until
the profile ends or something gives. Neither deletes anything: each returns on
the tick the decision is made, and the lifecycle tears down before it does
anything else.
"""

from __future__ import annotations

import math

from pydantic import BaseModel, ConfigDict

from chaosagent.execute import AppliedExperiment
from chaosagent.execute.kubernetes import K6_ENDED_STAGES
from chaosagent.loadtest.run import (
    LoadSample,
    LoadTestDeps,
    LoadTestRun,
    ScaleEvent,
    StopReason,
    slo_violation,
    step_readings,
)
from chaosagent.loadtest.signals import (
    advisory,
    cpu_recent_utilization_query,
    k6_active_users_query,
    k6_error_rate_query,
    k6_p95_seconds_query,
    k6_request_rate_query,
)
from chaosagent.loadtest.spec import LoadTestSpec, StepWindow
from chaosagent.observe import HypothesisResult

#: k6-operator ``status.stage`` values.
STAGE_STARTED = "started"
#: k6's exit code for "a threshold was crossed": the SLO, enforced by k6 itself.
K6_THRESHOLDS_FAILED = 99
#: The kernel's kill (128 + SIGKILL) — in a runner pod, almost always the OOM killer.
_KILLED = 137
#: Waiting for the runners to start polls at most this often.
_START_POLL_SECONDS = 2.0


def _window_at(windows: tuple[StepWindow, ...], elapsed: float) -> StepWindow:
    for window in windows:
        if elapsed < window.end:
            return window
    return windows[-1]


def number(value: float | None) -> float | None:
    """Normalise "no usable reading" (None or NaN) to None."""
    if value is None or math.isnan(value):
        return None
    return value


def describe_hypothesis_breach(spec: LoadTestSpec, breach: HypothesisResult) -> str:
    hypothesis = next(h for h in spec.hypotheses if h.name == breach.hypothesis_name)
    observed = "no data" if breach.value is None else f"value {breach.value}"
    return (
        f"steady-state hypothesis {breach.hypothesis_name!r} breached: {observed} "
        f"failed `{hypothesis.query} {hypothesis.comparator.value} {hypothesis.threshold}`"
    )


class RampOutcome(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    reason: StopReason
    detail: str | None = None
    breach_at: float | None = None
    #: Set when the stop says nothing about the workload: the load generator
    #: itself failed or was removed. The lifecycle fails such a run rather
    #: than report the level it died at as a breaking point.
    generator_failure: str | None = None


def _generator_failure(
    stage: str | None, exits: tuple[int | None, ...], *, early: bool
) -> str | None:
    """Why this stop is the load generator's own failure, or None when k6
    stopped on its thresholds (or nothing says otherwise). A runner that ends
    cleanly as the profile ends is the normal finish, so exit code 0 only
    counts against it when the stop is early."""
    if stage is None:
        return "something other than this run deleted the TestRun"
    suspects = [
        code for code in exits if code != K6_THRESHOLDS_FAILED and (early or code != 0)
    ]
    if not suspects:
        return None
    code = suspects[0]
    if code is None:
        return "a runner pod failed and its exit code could not be read"
    if code == 0:
        return "a runner pod ended on its own, without an error, before the profile did"
    if code == _KILLED:
        return (
            "a runner pod was killed (exit code 137, usually out of memory; raise "
            "parallelism so each runner carries fewer users)"
        )
    return f"a runner pod failed with exit code {code} (k6 exits 99 on a broken threshold)"


def _slo_breach(spec: LoadTestSpec, sample: LoadSample, streaks: dict[str, int]) -> str | None:
    """Judge the client-side SLO for this tick; a description once it has been
    broken ``consecutive_breaches`` ticks in a row. A tick with no reading
    neither counts toward a breach nor resets one in progress."""
    slo = spec.slo
    if slo is None:
        return None
    checks: list[tuple[str, float | None, float | None, str]] = [
        ("p95", sample.p95_ms, slo.p95_ms, "ms"),
        ("error-rate", sample.error_rate, slo.max_error_rate, ""),
    ]
    for key, observed, bound, unit in checks:
        if bound is None or observed is None:
            continue
        if observed <= bound:
            streaks[key] = 0
            continue
        streaks[key] = streaks.get(key, 0) + 1
        if streaks[key] >= slo.consecutive_breaches:
            if key == "p95":
                return (
                    f"p95 response time {observed:.0f}{unit} exceeded the SLO of "
                    f"{bound:g}{unit} at {sample.planned_users} users"
                )
            return (
                f"error rate {observed:.1%} exceeded the SLO of {bound:.1%} at "
                f"{sample.planned_users} users"
            )
    return None


def _step_breach(spec: LoadTestSpec, run: LoadTestRun, window: StepWindow) -> str | None:
    """Judge a step that has just ended, taken as a whole.

    The per-tick check needs breaches in a row, so a step whose latency crept
    over the bound only at its end slips past it; the step still failed its
    SLO, and pushing more users at the workload would measure nothing new.
    """
    violation = slo_violation(spec.slo, *step_readings(run.samples, window.index))
    if violation is None:
        return None
    return f"{violation} over the whole step at {window.users} users"


def _sample(
    spec: LoadTestSpec,
    deps: LoadTestDeps,
    test_id: str,
    window: StepWindow,
    *,
    at: float,
    elapsed: float,
) -> LoadSample:
    replicas = deps.read_replicas(spec.workload, spec.namespace)
    active_users = p95_ms = error_rate = rate = None
    if deps.remote_write_url:
        # The SLO readings decide whether the test stops, so their failures
        # propagate (blind is not a state we stay in). Context columns do not.
        p95_seconds = number(deps.metrics.scalar(k6_p95_seconds_query(test_id, window.index)))
        p95_ms = None if p95_seconds is None else p95_seconds * 1000.0
        error_rate = number(deps.metrics.scalar(k6_error_rate_query(test_id, window.index)))
        active_users = number(advisory(deps.metrics, k6_active_users_query(test_id)))
        rate = number(advisory(deps.metrics, k6_request_rate_query(test_id)))
    cpu = number(
        advisory(deps.metrics, cpu_recent_utilization_query(spec.namespace, spec.workload))
    )
    return LoadSample(
        at=at,
        elapsed=elapsed,
        step=window.index,
        planned_users=window.users_at(elapsed),
        holding=elapsed >= window.hold_start,
        replicas=replicas,
        active_users=active_users,
        p95_ms=p95_ms,
        error_rate=error_rate,
        requests_per_second=rate,
        cpu_utilization=cpu,
    )


def ramp(
    spec: LoadTestSpec,
    deps: LoadTestDeps,
    run: LoadTestRun,
    applied: AppliedExperiment,
    test_id: str,
) -> RampOutcome:
    """Tick until the profile ends or something gives. Returns on the tick the
    decision is made; the caller deletes the TestRun before anything else."""
    clock = deps.clock
    windows = spec.profile.windows()
    total = float(spec.profile.total_seconds)
    assert run.started_at is not None and run.baseline_replicas is not None
    hypothesis_streaks = [0] * len(spec.hypotheses)
    slo_streaks: dict[str, int] = {}
    replicas_before = run.baseline_replicas
    # k6 started a moment before we observed it, so it also ends a moment
    # before `total` on our clock; only an end well short of that is "early".
    early_margin = max(2 * spec.observe_interval_seconds, 10.0)
    while True:
        at = clock.now()
        elapsed = at - run.started_at
        window = _window_at(windows, elapsed)
        stage = deps.executor.stage(applied)
        exits = () if deps.runner_exits is None else tuple(deps.runner_exits(applied))
        sample = _sample(spec, deps, test_id, window, at=at, elapsed=elapsed)
        ended_step = run.samples[-1].step if run.samples else window.index
        run.samples.append(sample)
        run.stopped_elapsed = elapsed

        if sample.replicas != replicas_before:
            run.scale_events.append(
                ScaleEvent(
                    at=at,
                    elapsed=elapsed,
                    step=window.index,
                    planned_users=sample.planned_users,
                    from_replicas=replicas_before,
                    to_replicas=sample.replicas,
                )
            )
            replicas_before = sample.replicas

        for index, hypothesis in enumerate(spec.hypotheses):
            result = hypothesis.evaluate(deps.metrics, at=at)
            run.during_results.append(result)
            if result.satisfied:
                hypothesis_streaks[index] = 0
                continue
            hypothesis_streaks[index] += 1
            if hypothesis_streaks[index] >= hypothesis.consecutive_breaches:
                return RampOutcome(
                    reason=StopReason.HYPOTHESIS_BREACH,
                    detail=describe_hypothesis_breach(spec, result),
                    breach_at=at,
                )

        slo_detail = _slo_breach(spec, sample, slo_streaks)
        if slo_detail is None and ended_step != window.index:
            slo_detail = _step_breach(spec, run, windows[ended_step])
        if slo_detail is not None:
            return RampOutcome(reason=StopReason.SLO_BREACH, detail=slo_detail, breach_at=at)

        engine_ended = stage is None or stage in K6_ENDED_STAGES
        early = elapsed < total - early_margin
        # Runners ending as the profile ends is the normal finish — unless one
        # of them crashed, which is a failure whenever it happens.
        crashed = any(code not in (0, K6_THRESHOLDS_FAILED) for code in exits)
        if crashed or ((engine_ended or exits) and early):
            if stage is None:
                how = "the TestRun was deleted"
            elif engine_ended:
                how = f"the TestRun reported stage {stage!r}"
            else:
                # The survivors are deleted with the TestRun on this tick: left
                # running they would carry only part of the planned users.
                how = f"{len(exits)} of {spec.parallelism} runner pods exited"
            return RampOutcome(
                reason=StopReason.ENGINE_STOPPED,
                detail=(
                    f"k6 stopped {elapsed:.0f}s into a {total:.0f}s profile "
                    f"({how}) at {sample.planned_users} users"
                ),
                breach_at=at,
                generator_failure=_generator_failure(stage, exits, early=early),
            )

        if (
            spec.stop_on_autoscale
            and run.scale_events
            and sample.replicas > run.baseline_replicas
        ):
            return RampOutcome(reason=StopReason.AUTOSCALED)

        if elapsed >= total:
            last_step = _step_breach(spec, run, windows[-1])
            if last_step is not None:
                return RampOutcome(reason=StopReason.SLO_BREACH, detail=last_step, breach_at=at)
            return RampOutcome(reason=StopReason.COMPLETED)
        clock.sleep(spec.observe_interval_seconds)


def await_start(
    spec: LoadTestSpec, deps: LoadTestDeps, applied: AppliedExperiment
) -> tuple[float | None, str | None]:
    """Poll until k6 reports it is generating load. Returns (started_at, None)
    or (None, why it never started)."""
    clock = deps.clock
    deadline = clock.now() + spec.start_timeout_seconds
    poll = min(spec.observe_interval_seconds, _START_POLL_SECONDS)
    while True:
        stage = deps.executor.stage(applied)
        if stage == STAGE_STARTED:
            return clock.now(), None
        if stage is None:
            return None, (
                f"TestRun {applied.name!r} disappeared before generating any load "
                "(something else deleted it)"
            )
        if stage in K6_ENDED_STAGES:
            return None, (
                f"the load generator ended in stage {stage!r} before generating any "
                f"load; see `kubectl -n {applied.namespace} logs "
                f"job/{applied.name}-initializer` (the TestRun is deleted next, which "
                "removes its pods)"
            )
        if clock.now() >= deadline:
            return None, (
                f"the load generator did not start within {spec.start_timeout_seconds}s "
                f"(last stage: {stage or 'none reported'}); is the k6-operator "
                "running and can the runner image be pulled?"
            )
        clock.sleep(poll)

