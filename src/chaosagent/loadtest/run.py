"""The record of one load test, and the dependencies its lifecycle is handed.

Kept apart from the state machine (``lifecycle``) and the observation loop
(``ramp``) so the report and the runners can depend on the data without
importing either.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from chaosagent.agents.permission import ActionBinding, PermissionGate
from chaosagent.clock import Clock
from chaosagent.domain.actions import WorkloadRef
from chaosagent.domain.policy import PolicyDecision
from chaosagent.execute import AppliedExperiment
from chaosagent.loadtest.spec import LoadSlo, LoadTestSpec
from chaosagent.observe import HypothesisResult, ScalarSource
from chaosagent.policy import PolicyEngine
from chaosagent.registry import TargetRegistry


class LoadTestState(StrEnum):
    PLAN = "plan"
    PREFLIGHT = "preflight"
    BASELINE = "baseline"
    START = "start"
    RAMP = "ramp"
    VERIFY = "verify"
    ABORT = "abort"
    TEARDOWN = "teardown"
    REPORT = "report"
    DONE = "done"
    FAILED = "failed"


class StopReason(StrEnum):
    """Why load generation ended."""

    #: The whole profile ran; nothing broke.
    COMPLETED = "completed"
    #: The workload scaled up and the spec asked to stop there.
    AUTOSCALED = "autoscaled"
    #: The client-side SLO broke (seen by the lifecycle in the k6 metrics).
    SLO_BREACH = "slo_breach"
    #: One of the spec's own hypotheses broke.
    HYPOTHESIS_BREACH = "hypothesis_breach"
    #: k6 stopped before the profile ended — its own SLO thresholds tripped.
    ENGINE_STOPPED = "engine_stopped"

    @property
    def is_breach(self) -> bool:
        return self in (
            StopReason.SLO_BREACH,
            StopReason.HYPOTHESIS_BREACH,
            StopReason.ENGINE_STOPPED,
        )


class LoadExecutor(Protocol):
    """The slice of the executor the lifecycle drives (fakeable in tests)."""

    def dry_run(self, cr: dict[str, Any], binding: ActionBinding) -> None: ...

    def apply(self, cr: dict[str, Any], binding: ActionBinding) -> AppliedExperiment: ...

    def delete(self, applied: AppliedExperiment) -> None: ...

    def stage(self, applied: AppliedExperiment) -> str | None:
        """The TestRun's ``status.stage``: ``""`` before the operator reports
        one, None once the TestRun no longer exists."""
        ...


@dataclass
class LoadTestDeps:
    """Everything the state machine touches, injected for determinism."""

    registry: TargetRegistry
    engine: PolicyEngine
    gate: PermissionGate
    executor: LoadExecutor
    metrics: ScalarSource
    clock: Clock
    #: Live probes resolved outside the LLM.
    namespace_chaos_enabled: Callable[[str], bool]
    concurrent_experiments: Callable[[str], int]
    #: The workload's declared replica count, read from the API server (not
    #: Prometheus) so a scale-up is seen on the tick it happens.
    read_replicas: Callable[[WorkloadRef, str], int]
    #: Whether an alert/incident is firing for the namespace. None means "no
    #: probe wired" and is treated as no incident; the live runner supplies one.
    incident_active: Callable[[str], bool] | None = None
    #: namespace -> the k6 script installed there (None when the ConfigMap is
    #: missing). None for the callable itself means "no probe wired".
    installed_script: Callable[[str], str | None] | None = None
    #: Cluster-internal Prometheus remote-write URL. When set, k6 exports its
    #: metrics there and the lifecycle reads the SLO from them on every tick.
    remote_write_url: str | None = None
    #: Override for the k6 runner image (air-gapped or mirrored registries).
    runner_image: str | None = None
    #: The exit code of each of the TestRun's runner pods that has exited (None
    #: for an unreadable one). k6 enforces the SLO per runner, on that runner's
    #: share of the requests, so one can stop while the TestRun still reports
    #: ``started`` — and from then on fewer users are running than the profile
    #: says. The code tells a threshold stop (99) from a generator that failed.
    #: None for the callable itself means "no probe wired".
    runner_exits: Callable[[AppliedExperiment], Sequence[int | None]] | None = None


class LoadTransition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    state: LoadTestState
    at: float


class LoadSample(BaseModel):
    """Everything observed on one tick of the ramp."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    at: float
    #: Seconds since the load generator started.
    elapsed: float
    #: Index of the profile step this tick fell in.
    step: int
    #: Users the profile calls for at this instant (interpolated on ramps).
    planned_users: int
    #: True once the step's ramp is over and it is holding at its level.
    holding: bool
    replicas: int
    #: Signals below are None when unavailable.
    active_users: float | None = None
    p95_ms: float | None = None
    error_rate: float | None = None
    requests_per_second: float | None = None
    #: CPU in use as a fraction of what the workload's pods request.
    cpu_utilization: float | None = None


def step_readings(
    samples: Sequence[LoadSample], step: int
) -> tuple[float | None, float | None]:
    """The step's p95 (ms) and error rate, taken as a whole.

    k6's per-step series are cumulative within the step, so the last reading
    taken in the step is the reading for the whole step.
    """
    p95_ms = error_rate = None
    for sample in samples:
        if sample.step != step:
            continue
        if sample.p95_ms is not None:
            p95_ms = sample.p95_ms
        if sample.error_rate is not None:
            error_rate = sample.error_rate
    return p95_ms, error_rate


def slo_violation(
    slo: LoadSlo | None, p95_ms: float | None, error_rate: float | None
) -> str | None:
    """How these readings break the SLO, or None when they do not (a reading
    that is missing breaks nothing)."""
    if slo is None:
        return None
    if slo.p95_ms is not None and p95_ms is not None and p95_ms > slo.p95_ms:
        return f"p95 response time {p95_ms:.0f}ms exceeded the SLO of {slo.p95_ms:g}ms"
    if (
        slo.max_error_rate is not None
        and error_rate is not None
        and error_rate > slo.max_error_rate
    ):
        return f"error rate {error_rate:.1%} exceeded the SLO of {slo.max_error_rate:.1%}"
    return None


class ScaleEvent(BaseModel):
    """The workload's replica count changed while under load."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    at: float
    elapsed: float
    step: int
    planned_users: int
    from_replicas: int
    to_replicas: int


class LoadTestRun(BaseModel):
    """The full record of one load test — everything the report needs."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    spec: LoadTestSpec
    state: LoadTestState = LoadTestState.PLAN
    transitions: list[LoadTransition] = Field(default_factory=list)
    preflight: PolicyDecision | None = None
    cr_name: str | None = None
    #: Replica count read at PREFLIGHT, before any load.
    baseline_replicas: int | None = None
    #: The scaling workload's HPA bounds, when one exists and is visible.
    hpa_min_replicas: int | None = None
    hpa_max_replicas: int | None = None
    #: True if that HPA said, once the load had run, that it could not read the
    #: metric it scales on — it was never going to scale. None: not known.
    hpa_scaling_inactive: bool | None = None
    baseline_results: list[HypothesisResult] = Field(default_factory=list)
    during_results: list[HypothesisResult] = Field(default_factory=list)
    recovery_results: list[HypothesisResult] = Field(default_factory=list)
    samples: list[LoadSample] = Field(default_factory=list)
    scale_events: list[ScaleEvent] = Field(default_factory=list)
    #: Whether k6's own metrics were exported to Prometheus for this run.
    metrics_exported: bool = False
    #: When the load generator reported it had started.
    started_at: float | None = None
    #: Seconds of load generated before it ended, however it ended.
    stopped_elapsed: float | None = None
    stop_reason: StopReason | None = None
    #: Human-readable account of what broke (breach stops only).
    stop_detail: str | None = None
    breach_detected_at: float | None = None
    stopped_at: float | None = None
    final_replicas: int | None = None
    failure_reason: str | None = None
    #: Set if a teardown step could not be confirmed (the load still stops on
    #: its own: the profile is finite and k6 enforces its thresholds).
    rollback_error: str | None = None
    completed_at: float | None = None

    @property
    def breached(self) -> bool:
        return self.stop_reason is not None and self.stop_reason.is_breach

    @property
    def failed_from(self) -> LoadTestState | None:
        """The state the run was in when it failed (None unless FAILED)."""
        if self.state is not LoadTestState.FAILED:
            return None
        for transition in reversed(self.transitions):
            if transition.state is not LoadTestState.FAILED:
                return transition.state
        return None

