"""Shared rig for the in-cluster agent suites: a scripted RunBackend and the
small helpers for testing a worker thread without sleeping on a guess."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from chaosagent.agents.permission import PermissionGate, RunMode
from chaosagent.capacity import CapacityDeps
from chaosagent.clock import Clock
from chaosagent.domain.enums import EnvironmentTier, TargetKind
from chaosagent.domain.targets import CredentialRef, Target
from chaosagent.execute import ScaleExecutor
from chaosagent.experiment import LifecycleDeps
from chaosagent.loadtest import LoadTestDeps
from chaosagent.policy import PolicyEngine
from chaosagent.registry import TargetRegistry
from chaosagent.server import (
    AgentBackend,
    AgentConfig,
    RunAborted,
    RunJournal,
    RunKind,
    RunOutcome,
    RunQueue,
    RunRecord,
    ValidatedSpec,
)
from fakes import FakeClock, FakeExecutor, FakeLoadExecutor, FakeScaleApi, ScriptedPrometheus
from loadtest_rig import LoadMetrics, load_rig, load_spec

TOKEN = "s3cret-token"


def spec(title: str = "probe", **fields: Any) -> dict[str, Any]:
    return {"title": title, "namespace": "boutique", **fields}


class FakeBackend:
    """A RunBackend whose behaviour is read from the spec itself:

    ``{"behaviour": "block"}``  runs until :attr:`release` is set (or aborted)
    ``{"behaviour": "raise"}``  raises ``RuntimeError("boom")``
    ``{"exit_code": N}``        finishes with that exit code (default 0)
    ``{"teardown_error": "…"}`` an interrupted run notes that its teardown
                                failed, as the real lifecycles do
    """

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.executed: list[str] = []
        #: Titles whose run was interrupted and tore down on the way out.
        self.torn_down: list[str] = []
        self.dry_runs: list[bool] = []

    def validate(self, kind: RunKind, spec: dict[str, Any]) -> ValidatedSpec:
        if "title" not in spec:
            raise ValueError(f"invalid {kind.value} spec: title: Field required")
        return ValidatedSpec(
            kind=kind,
            title=str(spec["title"]),
            namespace=str(spec.get("namespace", "")),
            model=spec,
            document=dict(spec),
        )

    def execute(self, spec: ValidatedSpec, *, dry_run: bool, clock: Clock) -> RunOutcome:
        self.executed.append(spec.title)
        self.dry_runs.append(dry_run)
        self.started.set()
        behaviour = spec.model.get("behaviour")
        try:
            if behaviour == "raise":
                raise RuntimeError("boom")
            while behaviour == "block" and not self.release.is_set():
                clock.sleep(0.005)
        except BaseException as exc:
            self.torn_down.append(spec.title)
            if spec.model.get("teardown_error"):
                exc.add_note(str(spec.model["teardown_error"]))
            raise
        return RunOutcome(
            exit_code=int(spec.model.get("exit_code", 0)),
            state="done",
            summary=f"ran {spec.title}",
            report={"title": spec.title},
            text=f"report for {spec.title}",
        )


def wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    """Poll until ``predicate`` holds; fail the test if it never does."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition was not reached in time")
        time.sleep(0.002)


def finished(queue: RunQueue, run_id: str) -> RunRecord:
    """Block until the run is terminal and return its record."""
    wait_until(lambda: queue.get(run_id).status.is_terminal)
    return queue.get(run_id)


def make_queue(
    tmp_path: Path, backend: FakeBackend | None = None, **kwargs: Any
) -> tuple[RunQueue, FakeBackend]:
    backend = backend or FakeBackend()
    return RunQueue(backend, RunJournal(tmp_path / "runs"), **kwargs), backend


# -- a faked cluster behind the real backend ----------------------------------------

EXPERIMENT_QUERY = "replicas_available"
CAPACITY_QUERY = "latency_p95"

AGENT_TARGET = Target(
    id="kind-local",
    name="Local kind rig",
    kind=TargetKind.KUBERNETES,
    environment=EnvironmentTier.DEV,
    allowed_namespaces=["boutique"],
    credential=CredentialRef(service_account="agent-experimenter"),
)


def experiment_document(**overrides: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "title": "cartservice survives a one-third pod kill",
        "namespace": "boutique",
        "fault": {
            "fault_type": "pod_kill",
            "selector": {"app": "cartservice"},
            "ratio": 0.34,
            "duration_seconds": 60,
        },
        "hypotheses": [
            {"name": "replicas", "query": EXPERIMENT_QUERY, "comparator": ">=", "threshold": 1.0}
        ],
        "ttl_seconds": 300,
        "observe_interval_seconds": 5.0,
        "baseline_seconds": 10,
        "recovery_seconds": 10,
    }
    document.update(overrides)
    return document


def capacity_document(**overrides: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "title": "right-size cartservice",
        "namespace": "boutique",
        "workload": {"kind": "deployment", "name": "cartservice"},
        "desired_replicas": 3,
        "hypotheses": [
            {"name": "latency", "query": CAPACITY_QUERY, "comparator": "<", "threshold": 200.0}
        ],
        "ttl_seconds": 300,
        "observe_interval_seconds": 5.0,
        "baseline_seconds": 10,
        "settle_seconds": 30,
    }
    document.update(overrides)
    return document


def loadtest_document(**overrides: Any) -> dict[str, Any]:
    document = load_spec(**overrides).model_dump(mode="json")
    del document["target_id"]
    return document


class BridgeClock:
    """Deterministic time for the lifecycle, with the run's real clock deciding
    whether a sleep is still allowed — so an abort is testable without waiting."""

    def __init__(self, fake: FakeClock, run_clock: Clock) -> None:
        self._fake = fake
        self._run_clock = run_clock

    def now(self) -> float:
        return self._fake.now()

    def sleep(self, seconds: float) -> None:
        if getattr(self._run_clock, "aborted", False):
            raise RunAborted
        self._fake.sleep(seconds)


class FakeFactory:
    """A DepsFactory over the suite's fakes: the real registry, policy engine
    and permission gate around a faked cluster, metrics store and clock."""

    def __init__(
        self,
        *,
        load_metrics: LoadMetrics | None = None,
        experiment_metrics: Any = None,
        capacity_metrics: Any = None,
        chaos_enabled: bool = True,
    ) -> None:
        self.clock = FakeClock()
        self.load_executor = FakeLoadExecutor(clock=self.clock)
        self.executor = FakeExecutor(clock=self.clock)
        self.scale_api = FakeScaleApi(current=4)
        self.gates: list[PermissionGate] = []
        self.swept: list[str] = []
        self._load_metrics = load_metrics
        self._experiment_metrics = experiment_metrics
        self._capacity_metrics = capacity_metrics
        self._chaos_enabled = chaos_enabled

    def _registry(self) -> TargetRegistry:
        registry = TargetRegistry()
        registry.register(AGENT_TARGET)
        return registry

    def _gate(self) -> PermissionGate:
        gate = PermissionGate(mode=RunMode.EXPERIMENT, clock=self.clock)
        self.gates.append(gate)
        return gate

    def experiment(self, clock: Clock) -> LifecycleDeps:
        return LifecycleDeps(
            registry=self._registry(),
            engine=PolicyEngine(),
            gate=self._gate(),
            executor=self.executor,
            metrics=self._experiment_metrics or ScriptedPrometheus({EXPERIMENT_QUERY: [3.0]}),
            clock=BridgeClock(self.clock, clock),
            namespace_chaos_enabled=lambda namespace: self._chaos_enabled,
            concurrent_experiments=lambda namespace: 0,
        )

    def loadtest(self, clock: Clock) -> LoadTestDeps:
        deps, _, _, gate = load_rig(
            metrics=self._load_metrics,
            executor=self.load_executor,
            chaos_enabled=self._chaos_enabled,
        )
        self.gates.append(gate)
        deps.clock = BridgeClock(self.clock, clock)
        return deps

    def capacity(self, clock: Clock) -> CapacityDeps:
        gate = self._gate()
        return CapacityDeps(
            registry=self._registry(),
            engine=PolicyEngine(),
            gate=gate,
            executor=ScaleExecutor(self.scale_api, gate, clock=self.clock),
            metrics=self._capacity_metrics or ScriptedPrometheus({CAPACITY_QUERY: [100.0]}),
            clock=BridgeClock(self.clock, clock),
        )

    def sweep(self, namespace: str) -> list[str]:
        self.swept.append(namespace)
        return [f"PodChaos/leftover-in-{namespace}"]

    @property
    def write_slot_free(self) -> bool:
        return all(gate.active_binding() is None for gate in self.gates)


def make_backend(**factory_kwargs: Any) -> tuple[AgentBackend, FakeFactory]:
    factory = FakeFactory(**factory_kwargs)
    config = AgentConfig(
        target=AGENT_TARGET,
        prometheus_url="http://prometheus.monitoring.svc:9090",
        k6_remote_write_url="http://prometheus.monitoring.svc:9090/api/v1/write",
    )
    return AgentBackend(config, factory), factory
