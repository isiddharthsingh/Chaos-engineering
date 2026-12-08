"""The load-test report — the capacity answer, read off what was sampled.

Runs are produced by the real lifecycle over the shared fake rig, so the report
is scored against records shaped exactly like live ones.
"""

from __future__ import annotations

from chaosagent.loadtest import (
    LoadTestReport,
    LoadTestSpec,
    StopReason,
    build_loadtest_report,
    render_loadtest_text,
    run_loadtest_lifecycle,
)
from fakes import FakeLoadExecutor
from loadtest_rig import HYPOTHESIS_QUERY, LoadMetrics, load_rig, load_spec


def _three_steps(**overrides: object) -> LoadTestSpec:
    # 10 / 20 / 30 users, each 10s ramp + 20s hold: steps end at t=30, 60, 90.
    return load_spec(
        profile={
            "staircase": {
                "start_users": 10,
                "step_users": 10,
                "max_users": 30,
                "hold_seconds": 20,
                "ramp_seconds": 10,
            }
        },
        **overrides,
    )


def _report(spec: LoadTestSpec, **rig: object) -> LoadTestReport:
    deps, _, _, _ = load_rig(**rig)  # type: ignore[arg-type]
    return build_loadtest_report(run_loadtest_lifecycle(spec, deps))


def _ids(report: LoadTestReport) -> list[str]:
    return [suggestion.id for suggestion in report.suggestions]


def test_a_clean_run_reports_the_sustained_maximum_and_asks_for_a_higher_ceiling() -> None:
    report = _report(_three_steps(), metrics=LoadMetrics(p95_seconds={0: [0.1]}))

    assert report.stop_reason is StopReason.COMPLETED
    assert [step.status for step in report.steps] == ["completed"] * 3
    assert report.max_sustained_users == 30
    assert report.breaking_point_users is None
    assert report.users_before_autoscale is None and report.autoscale_trigger_users is None
    assert report.users_per_replica == 30.0
    assert report.answer == (
        "It held 30 users on 1 replica without scaling up and without a breach; the "
        "limit is above that."
    )
    assert _ids(report) == ["raise-the-ceiling"]


def test_autoscaling_splits_the_answer_at_the_last_step_before_it() -> None:
    # Preflight + ticks t=0..40 read 1 replica; at t=45 (step 1, 20 users) the
    # HPA has scaled to 2; the profile then completes.
    replicas: list[int | Exception] = [1] * 10 + [2]
    report = _report(_three_steps(), replicas=replicas, metrics=LoadMetrics(hpa=(1.0, 4.0)))

    assert report.users_before_autoscale == 10
    assert report.autoscale_trigger_users == 20
    assert report.max_sustained_users == 30
    assert report.users_per_replica == 10.0
    assert (report.baseline_replicas, report.peak_replicas, report.final_replicas) == (1, 2, 2)
    assert report.answer == (
        "10 users ran on 1 replica before any scaling; the workload scaled up at about "
        "20 users (1 -> 2 replicas); with autoscaling it held 30 users."
    )
    assert _ids(report) == []


def test_scaling_inside_the_first_step_has_no_users_before_autoscale() -> None:
    replicas: list[int | Exception] = [1, 1, 1, 2]
    report = _report(_three_steps(), replicas=replicas)

    assert report.users_before_autoscale is None
    assert report.autoscale_trigger_users == 10
    assert report.users_per_replica is None
    assert "before the first step of 10 users had completed" in report.answer
    # Seen live: a planner-written staircase began at 20 users, the workload
    # scaled at once, and the report had no number to give — so it says why.
    assert "start-lower" in _ids(report)
    start_lower = next(fix for fix in report.suggestions if fix.id == "start-lower")
    assert start_lower.text.startswith("It scaled up at the first step (10 users)")


def test_stopping_at_autoscale_reports_the_trigger() -> None:
    replicas: list[int | Exception] = [1] * 10 + [2]
    report = _report(_three_steps(stop_on_autoscale=True), replicas=replicas)

    assert report.stop_reason is StopReason.AUTOSCALED
    assert [step.status for step in report.steps] == ["completed", "interrupted", "not_reached"]
    assert report.max_sustained_users == 10
    assert report.users_before_autoscale == 10
    assert report.autoscale_trigger_users == 20
    assert report.breaking_point_users is None
    assert report.answer == (
        "10 users ran on 1 replica before any scaling; the workload scaled up at about "
        "20 users (1 -> 2 replicas)."
    )


def test_a_breach_with_no_scaling_reports_the_breaking_point_and_suggests_autoscaling() -> None:
    metrics = LoadMetrics(p95_seconds={0: [0.1], 1: [0.2], 2: [0.9]})
    report = _report(_three_steps(), metrics=metrics)

    assert report.stop_reason is StopReason.SLO_BREACH
    assert [step.status for step in report.steps] == ["completed", "completed", "interrupted"]
    assert report.max_sustained_users == 20
    # Step 2 ramps 20 -> 30 from t=60; two breaching ticks end it at t=65.
    assert report.breaking_point_users == 25
    assert report.time_to_stop_seconds == 0.0
    assert report.answer == (
        "It held 20 users on 1 replica and broke at about 25 users, and never scaled up."
    )
    assert _ids(report) == ["add-autoscaling"]
    assert report.steps[1].slo_ok is True and report.steps[2].slo_ok is False


def test_a_breach_at_the_autoscaler_ceiling_says_so_and_does_not_suggest_adding_an_hpa() -> None:
    # Seen live: the frontend was already at maxReplicas when the test began,
    # and the report suggested adding the autoscaler it already had.
    metrics = LoadMetrics(p95_seconds={0: [0.1], 1: [0.2], 2: [0.9]}, hpa=(1.0, 4.0))
    report = _report(_three_steps(), replicas=[4], metrics=metrics)

    assert report.answer == (
        "It held 20 users on 4 replicas and broke at about 25 users, already at its "
        "autoscaler's maximum of 4 replicas."
    )
    assert _ids(report) == ["raise-hpa-max"]
    assert "was already at its HPA maxReplicas (4)" in report.suggestions[0].text
    assert report.users_per_replica == 5.0
    assert "per replica: about 5 users at the highest level it held" in render_loadtest_text(
        report
    )


def test_a_breach_with_an_idle_autoscaler_suggests_scaling_earlier() -> None:
    metrics = LoadMetrics(p95_seconds={0: [0.1], 1: [0.2], 2: [0.9]}, hpa=(1.0, 4.0))
    report = _report(_three_steps(), metrics=metrics)

    assert report.answer.endswith("and its autoscaler did not scale it up.")
    assert _ids(report) == ["scale-earlier"]
    assert "An HPA is configured (1..4 replicas) but had not scaled" in (
        report.suggestions[0].text
    )


def test_a_breach_with_a_blind_autoscaler_says_it_could_not_act() -> None:
    # Seen live: the metrics API was down, the HPA read `cpu: <unknown>/50%`, and
    # the report blamed the HPA's threshold for something it could not see.
    metrics = LoadMetrics(
        p95_seconds={0: [0.1], 1: [0.2], 2: [0.9]}, hpa=(1.0, 4.0), hpa_inactive=1.0
    )
    report = _report(_three_steps(), metrics=metrics)

    assert report.hpa_scaling_inactive is True
    assert report.answer.endswith(
        "and its autoscaler could not act (it cannot read the metric it scales on)."
    )
    assert _ids(report) == ["fix-hpa-metrics"]
    assert "(HPA 1..4, not active)" in render_loadtest_text(report)


def test_a_clean_run_with_a_blind_autoscaler_does_not_credit_the_workload() -> None:
    metrics = LoadMetrics(p95_seconds={0: [0.1]}, hpa=(1.0, 4.0), hpa_inactive=1.0)
    report = _report(_three_steps(), metrics=metrics)

    assert report.stop_reason is StopReason.COMPLETED
    assert "its autoscaler could not have scaled it" in report.answer
    assert _ids(report) == ["fix-hpa-metrics"]


def test_an_unreadable_autoscaler_condition_is_not_reported_as_inactive() -> None:
    for reading in (None, 0.0, RuntimeError("prometheus is down")):
        metrics = LoadMetrics(
            p95_seconds={0: [0.1], 1: [0.2], 2: [0.9]}, hpa=(1.0, 4.0), hpa_inactive=reading
        )
        report = _report(_three_steps(), metrics=metrics)

        assert report.hpa_scaling_inactive is False
        assert _ids(report) == ["scale-earlier"]
        assert "not active" not in render_loadtest_text(report)


def test_a_blind_autoscaler_is_not_blamed_once_the_workload_has_scaled() -> None:
    # ScalingActive can flap; replicas that actually changed are the evidence.
    replicas: list[int | Exception] = [1] * 10 + [2]
    metrics = LoadMetrics(
        p95_seconds={0: [0.1], 1: [0.2], 2: [0.9]}, hpa=(1.0, 4.0), hpa_inactive=1.0
    )
    report = _report(_three_steps(), replicas=replicas, metrics=metrics)

    assert "fix-hpa-metrics" not in _ids(report)


def test_a_breach_after_scaling_suggests_scaling_earlier() -> None:
    replicas: list[int | Exception] = [1] * 10 + [2]
    metrics = LoadMetrics(p95_seconds={0: [0.1], 1: [0.2], 2: [0.9]}, hpa=(1.0, 2.0))
    report = _report(_three_steps(), replicas=replicas, metrics=metrics)

    assert report.breaking_point_users == 25
    assert "the SLO then broke at about 25 users" in report.answer
    # It also hit the HPA ceiling, so there was nothing left to scale into.
    assert _ids(report) == ["scale-earlier", "raise-hpa-max"]


def test_a_step_that_ended_over_its_slo_is_not_counted_as_held() -> None:
    # Seen live: "It held 60 users ... and broke at about 80" beside a step
    # table showing 546ms against a 500ms SLO at 60 users.
    over_at_the_end: list[float | None | Exception] = [0.1] * 5 + [0.6]
    metrics = LoadMetrics(p95_seconds={0: [0.1], 1: over_at_the_end, 2: [0.1]})
    report = _report(_three_steps(), metrics=metrics)

    assert report.stop_reason is StopReason.SLO_BREACH
    assert [step.status for step in report.steps] == ["completed", "completed", "interrupted"]
    assert [step.slo_ok for step in report.steps[:2]] == [True, False]
    assert report.max_sustained_users == 10
    assert report.breaking_point_users == 20
    assert report.users_per_replica == 10.0
    assert report.answer == (
        "It held 10 users on 1 replica and broke at about 20 users, and never scaled up."
    )
    table = render_loadtest_text(report).splitlines()
    assert any(line.split()[:2] == ["10", "completed"] for line in table)
    assert any(line.split()[:3] == ["20", "over", "SLO"] for line in table)


def test_a_first_step_that_ended_over_its_slo_says_so() -> None:
    over_at_the_end: list[float | None | Exception] = [0.1] * 5 + [0.6]
    report = _report(_three_steps(), metrics=LoadMetrics(p95_seconds={0: over_at_the_end}))

    assert report.max_sustained_users is None and report.breaking_point_users == 10
    assert report.users_per_replica is None
    assert report.answer == (
        "It broke at about 10 users on 1 replica: the first step of 10 users ran to "
        "its end over the SLO, and never scaled up."
    )


def test_one_slow_tick_inside_a_step_does_not_fail_the_step() -> None:
    # The verdict is the whole step's reading, not the worst moment in it.
    metrics = LoadMetrics(p95_seconds={0: [0.1, 0.9, 0.1], 1: [0.1], 2: [0.1]})
    report = _report(_three_steps(), metrics=metrics)

    assert report.stop_reason is StopReason.COMPLETED
    assert [step.slo_ok for step in report.steps] == [True, True, True]
    assert report.max_sustained_users == 30


def test_a_runner_that_exited_early_caps_the_figure_at_the_last_full_step() -> None:
    report = _report(
        _three_steps(parallelism=2),
        metrics=LoadMetrics(p95_seconds={0: [0.1], 1: [0.1]}),
        runner_exits=[()] * 8 + [(99,)],
    )

    assert report.stop_reason is StopReason.ENGINE_STOPPED
    assert report.max_sustained_users == 10 and report.breaking_point_users == 20
    assert "(1 of 2 runner pods exited)" in render_loadtest_text(report)


def test_a_breach_in_the_first_step_has_no_sustained_figure() -> None:
    report = _report(_three_steps(), metrics=LoadMetrics(p95_seconds={0: [0.9]}))

    assert report.max_sustained_users is None
    assert report.breaking_point_users == 5
    assert report.users_per_replica is None
    assert report.answer == (
        "It broke at about 5 users on 1 replica, before the first step of 10 users had "
        "completed, and never scaled up."
    )
    assert _ids(report) == ["add-autoscaling", "start-lower"]


def test_a_run_that_located_its_scale_up_is_not_told_to_start_lower() -> None:
    replicas: list[int | Exception] = [1] * 10 + [2]
    report = _report(_three_steps(), replicas=replicas)

    assert report.users_before_autoscale == 10
    assert "start-lower" not in _ids(report)


def test_k6_stopping_itself_is_a_breaking_point_and_asks_for_metric_export() -> None:
    executor = FakeLoadExecutor(stages=["started"] * 9 + ["error"])
    report = _report(_three_steps(), executor=executor, remote_write=False)

    assert report.stop_reason is StopReason.ENGINE_STOPPED
    assert report.metrics_exported is False
    assert report.max_sustained_users == 10
    assert report.breaking_point_users == 20
    assert _ids(report) == ["add-autoscaling", "export-k6-metrics"]
    assert all(step.p95_ms is None for step in report.steps)


def test_step_rows_carry_the_last_cumulative_reading_and_the_replica_range() -> None:
    replicas: list[int | Exception] = [1] * 10 + [2]
    metrics = LoadMetrics(
        p95_seconds={0: [0.10, 0.12, 0.14], 1: [0.2], 2: [0.3]},
        error_rate={0: [0.0], 1: [0.01], 2: [0.02]},
        cpu=[0.2, 0.4, 0.9, 0.6],
    )
    report = _report(_three_steps(), replicas=replicas, metrics=metrics)

    first, second, third = report.steps
    assert (first.users, first.hold_seconds, first.samples) == (10, 20.0, 6)
    assert first.p95_ms == 140.0 and first.error_rate == 0.0
    assert (first.replicas_min, first.replicas_max) == (1, 1)
    assert (second.replicas_min, second.replicas_max) == (1, 2)
    assert second.p95_ms == 200.0 and second.error_rate == 0.01
    assert first.cpu_utilization_peak == 0.9
    assert third.slo_ok is True


def test_a_failed_run_has_no_answer_and_no_suggestions() -> None:
    report = _report(_three_steps(), chaos_enabled=False)

    assert report.answer.startswith("no answer — the test did not complete: policy pre-flight")
    assert report.stop_reason is None
    assert report.suggestions == ()
    assert all(step.status == "not_reached" for step in report.steps)


def test_hypotheses_get_a_verdict_per_phase() -> None:
    spec = _three_steps(
        hypotheses=[
            {"name": "up", "query": HYPOTHESIS_QUERY, "comparator": ">", "threshold": 0}
        ]
    )
    report = _report(spec, metrics=LoadMetrics(hypothesis=[1.0]))

    (verdict,) = report.hypotheses
    assert verdict.name == "up" and verdict.held_under_load
    assert verdict.baseline.samples > 0 and verdict.during.samples > 0
    assert verdict.recovery.samples > 0


def test_a_stop_on_a_hypothesis_is_not_reported_as_an_slo_break() -> None:
    # No SLO is declared at all: the prose must name what actually gave.
    spec = _three_steps(
        slo=None,
        hypotheses=[
            {"name": "up", "query": HYPOTHESIS_QUERY, "comparator": ">", "threshold": 0}
        ],
    )
    metrics = LoadMetrics(hypothesis=[1.0] * 12 + [0.0], hpa=(1, 4))
    report = _report(spec, metrics=metrics, replicas=[1, 1, 1, 1, 2])

    assert report.stop_reason is StopReason.HYPOTHESIS_BREACH
    assert "a steady-state condition then broke at about" in report.answer
    said = report.answer + " ".join(suggestion.text for suggestion in report.suggestions)
    assert "scale-earlier" in _ids(report) and "the SLO" not in said


def test_the_report_is_pure() -> None:
    deps, _, _, _ = load_rig(metrics=LoadMetrics(p95_seconds={0: [0.1]}))
    run = run_loadtest_lifecycle(_three_steps(), deps)
    assert build_loadtest_report(run) == build_loadtest_report(run)


def test_text_rendering_leads_with_the_answer_and_tabulates_reached_steps() -> None:
    replicas: list[int | Exception] = [1] * 10 + [2]
    metrics = LoadMetrics(p95_seconds={0: [0.1], 1: [0.2], 2: [0.9]}, hpa=(1.0, 4.0))
    text = render_loadtest_text(_report(_three_steps(), replicas=replicas, metrics=metrics))

    assert "state      : DONE (STOPPED ON SLO BREACH)" in text
    assert "workload   : deployment/frontend  replicas 1 -> 2 at peak  (HPA 1..4)" in text
    assert "answer     : 10 users ran on 1 replica before any scaling" in text
    assert "stopped    : p95 response time 900ms exceeded the SLO of 500ms at 25 users" in text
    assert "detected->load deleted in 0.0s" in text
    assert "  - at about 20 users (t+45s): 1 -> 2 replicas" in text
    assert "per replica: about 10 users before anything scaled" in text
    assert "[scale-earlier]" in text
    # Three steps were reached; none is reported as skipped.
    assert "not reached" not in text


def test_text_rendering_counts_steps_that_were_never_reached() -> None:
    text = render_loadtest_text(
        _report(_three_steps(), metrics=LoadMetrics(p95_seconds={0: [0.9]}))
    )
    assert "(2 later steps not reached)" in text


def test_text_rendering_of_a_failed_run_shows_the_reason() -> None:
    text = render_loadtest_text(_report(_three_steps(), installed=None))
    assert "state      : FAILED" in text
    assert "failure    : the k6 scenario script is not installed" in text
    assert "steps      :" not in text
