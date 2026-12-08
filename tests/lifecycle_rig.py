"""Shared rig for the experiment-lifecycle suites: the real registry, engine
and permission gate around a faked cluster, metrics store and clock."""

from __future__ import annotations

from chaosagent.agents.permission import PermissionGate, RunMode
from chaosagent.domain.enums import EnvironmentTier, TargetKind
from chaosagent.domain.targets import CredentialRef, Target
from chaosagent.experiment import ExperimentSpec, LifecycleDeps
from chaosagent.policy import PolicyEngine
from chaosagent.registry import TargetRegistry
from fakes import FakeClock, FakeExecutor, ScriptedPrometheus

QUERY = "replicas_available"
#: A k6 load block for an experiment that runs under load.
LOAD = {"script_configmap": "checkout-load", "duration_seconds": 60, "ttl_seconds": 300}


def experiment_spec(**overrides: object) -> ExperimentSpec:
    base: dict[str, object] = {
        "title": "cartservice survives a one-third pod kill",
        "target_id": "kind-local",
        "namespace": "boutique",
        "fault": {
            "fault_type": "pod_kill",
            "selector": {"app": "cartservice"},
            "ratio": 0.34,
            "duration_seconds": 60,
        },
        "hypotheses": [
            {"name": "replicas", "query": QUERY, "comparator": ">=", "threshold": 1.0}
        ],
        "ttl_seconds": 300,
        "observe_interval_seconds": 5.0,
        "baseline_seconds": 10,
        "recovery_seconds": 10,
    }
    base.update(overrides)
    return ExperimentSpec.model_validate(base)


def experiment_deps(
    metrics: ScriptedPrometheus,
    *,
    clock: FakeClock | None = None,
    executor: FakeExecutor | None = None,
    chaos_enabled: bool = True,
    concurrent: int = 0,
) -> LifecycleDeps:
    clock = clock or FakeClock()
    registry = TargetRegistry()
    registry.register(
        Target(
            id="kind-local",
            name="Local kind rig",
            kind=TargetKind.KUBERNETES,
            environment=EnvironmentTier.DEV,
            allowed_namespaces=["boutique"],
            credential=CredentialRef(service_account="agent-experimenter"),
        )
    )
    return LifecycleDeps(
        registry=registry,
        engine=PolicyEngine(),
        gate=PermissionGate(mode=RunMode.EXPERIMENT, clock=clock),
        executor=executor or FakeExecutor(clock=clock),
        metrics=metrics,
        clock=clock,
        namespace_chaos_enabled=lambda ns: chaos_enabled,
        concurrent_experiments=lambda ns: concurrent,
    )
