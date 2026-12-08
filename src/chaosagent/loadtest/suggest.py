"""The load-test report's suggested fixes.

A deterministic table: a fix appears iff its trigger condition is present in
the run record, so two runs of the same test are directly comparable. Advisory
text only — nothing here is ever applied.
"""

from __future__ import annotations

from chaosagent.analyze.report import Suggestion
from chaosagent.loadtest.run import LoadTestRun, ScaleEvent, StopReason


def at_hpa_ceiling(run: LoadTestRun, replicas: int | None) -> bool:
    return (
        run.hpa_max_replicas is not None
        and replicas is not None
        and replicas >= run.hpa_max_replicas
    )


def what_gave(run: LoadTestRun) -> str:
    """What the breaking point was a breach of, for the report's prose: a
    test stopped by one of its PromQL hypotheses did not break "the SLO"."""
    if run.stop_reason is StopReason.HYPOTHESIS_BREACH:
        return "a steady-state condition"
    return "the SLO"


def suggest(
    run: LoadTestRun,
    *,
    max_sustained: int | None,
    before_autoscale: int | None,
    scale_up: ScaleEvent | None,
    breaking_point: int | None,
    peak_replicas: int | None,
) -> tuple[Suggestion, ...]:
    """The fixes this run's data supports, in the order they are printed."""
    if run.stop_reason is None:
        return ()
    suggestions: list[Suggestion] = []
    gave = what_gave(run)
    at_ceiling = at_hpa_ceiling(run, peak_replicas)
    hpa_blind = bool(run.hpa_scaling_inactive) and scale_up is None and not at_ceiling
    if hpa_blind:
        suggestions.append(
            Suggestion(
                id="fix-hpa-metrics",
                text=(
                    f"An HPA is configured ({run.hpa_min_replicas}.."
                    f"{run.hpa_max_replicas} replicas) but reported ScalingActive=False "
                    "during the test: it cannot read the metric it scales on, so it "
                    "would not have scaled at any load. Check that metrics-server (or "
                    "the HPA's metrics adapter) is healthy and that the pods declare "
                    "the resource request the target is a percentage of, then re-run — "
                    "these figures describe the starting replicas only."
                ),
            )
        )
    if breaking_point is not None and scale_up is None and not at_ceiling and not hpa_blind:
        if run.hpa_max_replicas is None:
            suggestions.append(
                Suggestion(
                    id="add-autoscaling",
                    text=(
                        f"The workload never scaled before {gave} broke at about "
                        f"{breaking_point} users. Add an HPA (or raise the replica count) "
                        "so capacity grows before that point."
                    ),
                )
            )
        else:
            suggestions.append(
                Suggestion(
                    id="scale-earlier",
                    text=(
                        f"An HPA is configured ({run.hpa_min_replicas}.."
                        f"{run.hpa_max_replicas} replicas) but had not scaled when {gave} "
                        f"broke at about {breaking_point} users. Lower its target "
                        "utilization, or scale on a signal that moves sooner."
                    ),
                )
            )
    if breaking_point is not None and scale_up is not None:
        suggestions.append(
            Suggestion(
                id="scale-earlier",
                text=(
                    f"It scaled at about {scale_up.planned_users} users but {gave} still "
                    f"broke at about {breaking_point}. Lower the HPA target utilization "
                    "or raise minReplicas so new pods are serving before that point."
                ),
            )
        )
    if at_ceiling and scale_up is not None:
        suggestions.append(
            Suggestion(
                id="raise-hpa-max",
                text=(
                    f"The HPA reached its maxReplicas ({run.hpa_max_replicas}) during the "
                    "test; beyond that load there is no headroom left to scale into."
                ),
            )
        )
    elif at_ceiling and breaking_point is not None:
        suggestions.append(
            Suggestion(
                id="raise-hpa-max",
                text=(
                    f"The workload was already at its HPA maxReplicas "
                    f"({run.hpa_max_replicas}), so nothing could scale when {gave} broke "
                    f"at about {breaking_point} users. Raise maxReplicas, or give each "
                    "pod more CPU."
                ),
            )
        )
    if (
        run.stop_reason is StopReason.COMPLETED
        and breaking_point is None
        and scale_up is None
        and max_sustained is not None
        and not hpa_blind
    ):
        suggestions.append(
            Suggestion(
                id="raise-the-ceiling",
                text=(
                    f"Nothing gave at {max_sustained} users. Re-run with a higher "
                    "profile ceiling to find where it scales or breaks."
                ),
            )
        )
    first_step = run.spec.profile.expanded()[0].users
    scaled_in_first = scale_up is not None and before_autoscale is None
    broke_in_first = scale_up is None and breaking_point is not None and max_sustained is None
    if scaled_in_first or broke_in_first:
        what = "scaled up" if scaled_in_first else "broke"
        suggestions.append(
            Suggestion(
                id="start-lower",
                text=(
                    f"It {what} at the first step ({first_step} users), so the point "
                    f"where that happens is somewhere under {first_step} users and this "
                    "run cannot say where. Re-run starting from a few users, in smaller "
                    "steps."
                ),
            )
        )
    if run.spec.slo is not None and not run.metrics_exported:
        suggestions.append(
            Suggestion(
                id="export-k6-metrics",
                text=(
                    "k6 metrics were not exported, so the latency and error columns are "
                    "empty and the breaking point comes from k6 stopping itself. Set the "
                    "Prometheus remote-write URL (--k6-remote-write-url) for per-step "
                    "figures."
                ),
            )
        )
    return tuple(suggestions)
