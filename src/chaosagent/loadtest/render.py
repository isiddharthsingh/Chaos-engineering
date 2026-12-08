"""Render a load-test report as text, in the style of the other run reports."""

from __future__ import annotations

from chaosagent.loadtest.report import LoadTestReport, StepResult, plural
from chaosagent.loadtest.run import StopReason


def _cell(value: float | None, pattern: str) -> str:
    return "-" if value is None else pattern.format(value)


def _replica_cell(step: StepResult) -> str:
    if step.replicas_min is None or step.replicas_max is None:
        return "-"
    if step.replicas_min == step.replicas_max:
        return str(step.replicas_min)
    return f"{step.replicas_min}->{step.replicas_max}"


_STATE_NOTES: dict[StopReason, str] = {
    StopReason.COMPLETED: "PROFILE COMPLETED",
    StopReason.AUTOSCALED: "STOPPED AT AUTOSCALE",
    StopReason.SLO_BREACH: "STOPPED ON SLO BREACH",
    StopReason.HYPOTHESIS_BREACH: "STOPPED ON HYPOTHESIS BREACH",
    StopReason.ENGINE_STOPPED: "K6 STOPPED ITSELF",
}


def render_loadtest_text(report: LoadTestReport) -> str:
    """Human-readable summary for the CLI, in the run-report style."""
    note = f" ({_STATE_NOTES[report.stop_reason]})" if report.stop_reason is not None else ""
    lines = [
        f"load test  : {report.title}",
        f"run        : {report.run_id}  target={report.target_id}  ns={report.namespace}",
    ]
    workload = f"workload   : {report.workload}"
    if report.baseline_replicas is not None:
        workload += f"  replicas {report.baseline_replicas}"
        if report.peak_replicas is not None and report.peak_replicas != report.baseline_replicas:
            workload += f" -> {report.peak_replicas} at peak"
    if report.hpa_min_replicas is not None and report.hpa_max_replicas is not None:
        inactive = ", not active" if report.hpa_scaling_inactive else ""
        workload += f"  (HPA {report.hpa_min_replicas}..{report.hpa_max_replicas}{inactive})"
    lines.append(workload)
    lines.append(f"state      : {report.state.value.upper()}{note}")
    lines.append(f"answer     : {report.answer}")
    if report.stop_detail:
        lines.append(f"stopped    : {report.stop_detail}")
        if report.time_to_stop_seconds is not None:
            lines.append(
                f"             detected->load deleted in {report.time_to_stop_seconds:.1f}s"
            )
    if report.failure_reason:
        lines.append(f"failure    : {report.failure_reason}")
    if report.rollback_error:
        lines.append(f"teardown   : UNCONFIRMED — {report.rollback_error}")
    reached = [step for step in report.steps if step.status != "not_reached"]
    if reached:
        lines.append("steps      :")
        lines.append("   users  status       replicas  cpu    p95      errors  req/s")
        for step in reached:
            # A step can run to its end and still have failed its SLO.
            over = step.status == "completed" and step.slo_ok is False
            status = "over SLO" if over else step.status
            lines.append(
                f"  {step.users:>6}  {status:<11}  {_replica_cell(step):<8}  "
                f"{_cell(step.cpu_utilization_peak, '{:.0%}'):<5}  "
                f"{_cell(step.p95_ms, '{:.0f}ms'):<7}  "
                f"{_cell(step.error_rate, '{:.1%}'):<6}  "
                f"{_cell(step.requests_per_second, '{:.1f}')}"
            )
        skipped = len(report.steps) - len(reached)
        if skipped:
            lines.append(f"  ({plural(skipped, 'later step')} not reached)")
    if report.scale_events:
        lines.append("scaling    :")
        for event in report.scale_events:
            lines.append(
                f"  - at about {event.planned_users} users (t+{event.elapsed:.0f}s): "
                f"{event.from_replicas} -> {event.to_replicas} replicas"
            )
    if report.users_per_replica is not None:
        when = (
            "before anything scaled"
            if report.autoscale_trigger_users is not None
            else "at the highest level it held"
        )
        lines.append(f"per replica: about {report.users_per_replica:.0f} users {when}")
    if report.hypotheses:
        lines.append("hypotheses :")
        for verdict in report.hypotheses:
            if (verdict.baseline.samples, verdict.during.samples) == (0, 0):
                lines.append(f"  - {verdict.name}: not exercised (no samples taken)")
                continue
            lines.append(
                f"  - {verdict.name}: baseline {verdict.baseline.satisfied}/"
                f"{verdict.baseline.samples}, under load {verdict.during.satisfied}/"
                f"{verdict.during.samples}, recovery {verdict.recovery.satisfied}/"
                f"{verdict.recovery.samples}"
                f" ({'held under load' if verdict.held_under_load else 'BREACHED under load'})"
            )
    if report.suggestions:
        lines.append("suggested fixes:")
        for suggestion in report.suggestions:
            lines.append(f"  - [{suggestion.id}] {suggestion.text}")
    return "\n".join(lines)
