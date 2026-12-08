"""Shared rig for the capacity CLI suites: the real registry, engine and
permission gate around a faked scale API, metrics store and clock."""

from __future__ import annotations

import json
from pathlib import Path

from chaosagent.agents.permission import PermissionGate, RunMode
from chaosagent.capacity import CapacityDeps, WorkloadRef
from chaosagent.capacity.runner import ScaleDeps
from chaosagent.domain.enums import EnvironmentTier, TargetKind
from chaosagent.domain.targets import CredentialRef, Target
from chaosagent.execute import ScaleExecutor
from chaosagent.policy import PolicyEngine
from chaosagent.registry import TargetRegistry
from fakes import FakeClock, FakeScaleApi, ScriptedPrometheus

QUERY = "latency_p95"
REF = WorkloadRef(kind="deployment", name="cartservice")

SPEC = {
    "title": "right-size cartservice to observed load",
    "target_id": "kind-local",
    "namespace": "boutique",
    "workload": {"kind": "deployment", "name": "cartservice"},
    "desired_replicas": 3,
    "hypotheses": [
        {"name": "latency", "query": QUERY, "comparator": "<", "threshold": 200.0}
    ],
    "ttl_seconds": 300,
    "observe_interval_seconds": 5.0,
    "baseline_seconds": 10,
    "settle_seconds": 30,
}


def registry() -> TargetRegistry:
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
    return registry


def scale_deps(
    values: list[float | None], *, current: int = 4
) -> tuple[ScaleDeps, FakeScaleApi]:
    clock = FakeClock()
    gate = PermissionGate(mode=RunMode.EXPERIMENT, clock=clock)
    api = FakeScaleApi(current=current)
    lifecycle = CapacityDeps(
        registry=registry(),
        engine=PolicyEngine(),
        gate=gate,
        executor=ScaleExecutor(api, gate, clock=clock),
        metrics=ScriptedPrometheus({QUERY: values}),
        clock=clock,
    )
    return ScaleDeps(lifecycle=lifecycle), api


def spec_file(tmp_path: Path, spec: dict[str, object] | None = None) -> Path:
    path = tmp_path / "capacity.json"
    path.write_text(json.dumps(spec or SPEC))
    return path
