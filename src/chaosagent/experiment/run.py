"""The record of one experiment run, and the dependencies its lifecycle is handed.

Kept apart from the state machine so the analyst, the suite scheduler and the
runners can depend on the data without importing the lifecycle itself.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from chaosagent.agents.permission import ActionBinding, PermissionGate
from chaosagent.clock import Clock
from chaosagent.domain.policy import PolicyDecision
from chaosagent.execute import AppliedExperiment, InjectionStatus
from chaosagent.experiment.spec import ExperimentSpec
from chaosagent.observe import HypothesisResult, ScalarSource
from chaosagent.policy import PolicyEngine
from chaosagent.registry import TargetRegistry


class ExperimentState(StrEnum):
    PLAN = "plan"
    PREFLIGHT = "preflight"
    BASELINE = "baseline"
    INJECT = "inject"
    OBSERVE = "observe"
    VERIFY = "verify"
    ABORT = "abort"
    ROLLBACK = "rollback"
    REPORT = "report"
    DONE = "done"
    FAILED = "failed"


class ExperimentExecutor(Protocol):
    """The slice of the executor the lifecycle drives (fakeable in tests)."""

    def dry_run(self, cr: dict[str, Any], binding: ActionBinding) -> None: ...

    def apply(self, cr: dict[str, Any], binding: ActionBinding) -> AppliedExperiment: ...

    def delete(self, applied: AppliedExperiment) -> None: ...


@dataclass
class LifecycleDeps:
    """Everything the state machine touches, injected for determinism."""

    registry: TargetRegistry
    engine: PolicyEngine
    gate: PermissionGate
    executor: ExperimentExecutor
    metrics: ScalarSource
    clock: Clock
    #: Live probes resolved outside the LLM: is the namespace opted in, and how
    #: many chaosagent experiments already exist there.
    namespace_chaos_enabled: Callable[[str], bool]
    concurrent_experiments: Callable[[str], int]
    #: Whether an alert/incident is firing for the namespace. None means "no
    #: probe wired" and is treated as no incident; the live runner supplies one.
    incident_active: Callable[[str], bool] | None = None
    #: Whether a ConfigMap exists in a namespace — (namespace, name) -> bool. A
    #: k6 TestRun referencing a missing script ConfigMap is admitted but never
    #: starts any load, so PREFLIGHT refuses when this probe says missing. None
    #: means "no probe wired"; the live runner supplies one.
    configmap_exists: Callable[[str, str], bool] | None = None
    #: What the engine says about whether an applied resource ever took effect
    #: (see :class:`InjectionStatus`). None means "no probe wired": the run is
    #: then scored on the hypotheses alone, as before. The live runner wires it.
    injection_status: Callable[[AppliedExperiment], InjectionStatus] | None = None
    #: Whether an applied resource still exists. Checked after the recovery
    #: window: a delete that was accepted but is stuck on a finalizer leaves the
    #: fault's CR behind, which then blocks every later run. None means "no
    #: probe wired".
    still_exists: Callable[[AppliedExperiment], bool] | None = None
    #: Override for the k6 runner image of an experiment's load.
    k6_image: str | None = None


class StateTransition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    state: ExperimentState
    at: float


class ExperimentRun(BaseModel):
    """The full record of one run — everything the analyst needs to score it."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    spec: ExperimentSpec
    state: ExperimentState = ExperimentState.PLAN
    transitions: list[StateTransition] = Field(default_factory=list)
    baseline_results: list[HypothesisResult] = Field(default_factory=list)
    during_results: list[HypothesisResult] = Field(default_factory=list)
    recovery_results: list[HypothesisResult] = Field(default_factory=list)
    preflight: PolicyDecision | None = None
    cr_name: str | None = None
    cr_namespace: str | None = None
    injected_at: float | None = None
    breach_detected_at: float | None = None
    aborted_at: float | None = None
    abort_reason: str | None = None
    failure_reason: str | None = None
    #: Set when the engine reports the fault (or the load) was admitted but
    #: never took effect: the windows were sampled, but they measured nothing.
    no_effect_reason: str | None = None
    #: Set if a teardown delete could not be confirmed (the fault self-reverts on
    #: its own duration regardless — this flags that we could not verify it).
    rollback_error: str | None = None
    completed_at: float | None = None

    @property
    def aborted(self) -> bool:
        return self.aborted_at is not None

    @property
    def failed_from(self) -> ExperimentState | None:
        """The state the run was in when it failed (None unless FAILED)."""
        if self.state is not ExperimentState.FAILED:
            return None
        for transition in reversed(self.transitions):
            if transition.state is not ExperimentState.FAILED:
                return transition.state
        return None
