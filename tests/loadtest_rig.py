"""Shared rig for the load-test suites: the real registry, engine and
permission gate around a faked cluster, metrics store and clock."""

from __future__ import annotations

from collections.abc import Callable

from chaosagent.agents.permission import PermissionGate, RunMode
from chaosagent.domain.actions import WorkloadRef
from chaosagent.domain.enums import EnvironmentTier, TargetKind
from chaosagent.domain.policy import PolicyConfig
from chaosagent.domain.targets import CredentialRef, Target
from chaosagent.execute import AppliedExperiment
from chaosagent.loadtest import LoadTestDeps, LoadTestSpec, scenario_script
from chaosagent.policy import PolicyEngine
from chaosagent.registry import TargetRegistry
from fakes import FakeClock, FakeLoadExecutor, Journal

HYPOTHESIS_QUERY = "frontend_up"
REMOTE_WRITE = "http://prometheus.monitoring.svc:9090/api/v1/write"

Script = list[float | None | Exception]

class LoadMetrics:
    """ScalarSource keyed by *what* a query reads rather than its exact text
    (the run id in the k6 queries is random). Each reading is a script whose
    last entry repeats; an Exception entry is raised; unscripted readings are
    absent (None)."""

    def __init__(
        self,
        *,
        p95_seconds: dict[int, Script] | None = None,
        error_rate: dict[int, Script] | None = None,
        hypothesis: Script | None = None,
        hpa: tuple[float, float] | None = None,
        hpa_inactive: float | None | Exception = None,
        cpu: Script | None = None,
    ) -> None:
        self._scripts: dict[str, Script] = {}
        for step, script in (p95_seconds or {}).items():
            self._scripts[f"p95:{step}"] = script
        for step, script in (error_rate or {}).items():
            self._scripts[f"errors:{step}"] = script
        if hypothesis is not None:
            self._scripts["hypothesis"] = hypothesis
        if cpu is not None:
            self._scripts["cpu"] = cpu
        self._hpa = hpa
        self._hpa_inactive = hpa_inactive
        self._cursor: dict[str, int] = {}
        self.queries: list[str] = []

    def _key(self, query: str) -> str | None:
        step = query.split('step="')[1].split('"')[0] if 'step="' in query else ""
        if query == HYPOTHESIS_QUERY:
            return "hypothesis"
        if "k6_http_req_duration_p95" in query:
            return f"p95:{step}"
        if "expected_response" in query:
            return f"errors:{step}"
        if "container_cpu_usage_seconds_total" in query:
            return "cpu"
        return None

    def scalar(self, query: str) -> float | None:
        self.queries.append(query)
        if "kube_horizontalpodautoscaler_spec_min_replicas" in query:
            return None if self._hpa is None else self._hpa[0]
        if "kube_horizontalpodautoscaler_spec_max_replicas" in query:
            return None if self._hpa is None else self._hpa[1]
        if "kube_horizontalpodautoscaler_status_condition" in query:
            if isinstance(self._hpa_inactive, Exception):
                raise self._hpa_inactive
            return self._hpa_inactive
        key = self._key(query)
        if key is None or key not in self._scripts:
            return None
        script = self._scripts[key]
        index = min(self._cursor.get(key, 0), len(script) - 1)
        self._cursor[key] = index + 1
        value = script[index]
        if isinstance(value, Exception):
            raise value
        return value


def load_spec(**overrides: object) -> LoadTestSpec:
    base: dict[str, object] = {
        "title": "how many shoppers can the frontend hold",
        "target_id": "kind-local",
        "namespace": "boutique",
        "workload": {"kind": "deployment", "name": "frontend"},
        "journey": {"requests": [{"name": "home", "url": "http://frontend/"}]},
        # Two steps of 10s ramp + 20s hold: 10 users to t=30, 20 users to t=60.
        "profile": {
            "steps": [
                {"users": 10, "hold_seconds": 20, "ramp_seconds": 10},
                {"users": 20, "hold_seconds": 20, "ramp_seconds": 10},
            ]
        },
        "slo": {"p95_ms": 500, "max_error_rate": 0.05},
        "ttl_seconds": 600,
        "observe_interval_seconds": 5.0,
        "baseline_seconds": 10,
        "recovery_seconds": 10,
        "start_timeout_seconds": 30,
    }
    base.update(overrides)
    return LoadTestSpec.model_validate(base)


def replica_script(values: list[int | Exception]) -> Callable[[WorkloadRef, str], int]:
    cursor = {"index": 0}

    def read(workload: WorkloadRef, namespace: str) -> int:
        index = min(cursor["index"], len(values) - 1)
        cursor["index"] += 1
        value = values[index]
        if isinstance(value, BaseException):
            raise value
        return value

    return read


def load_rig(
    *,
    metrics: LoadMetrics | None = None,
    executor: FakeLoadExecutor | None = None,
    replicas: list[int | Exception] | None = None,
    chaos_enabled: bool = True,
    concurrent: int = 0,
    incident: bool = False,
    installed: str | None | Exception = "shipped",
    remote_write: bool = True,
    registered: bool = True,
    config: PolicyConfig | None = None,
    journal: Journal | None = None,
    runner_exits: list[tuple[int | None, ...] | Exception] | None = None,
) -> tuple[LoadTestDeps, FakeLoadExecutor, FakeClock, PermissionGate]:
    journal = journal if journal is not None else []
    clock = FakeClock(journal=journal)
    registry = TargetRegistry()
    if registered:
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
    gate = PermissionGate(mode=RunMode.EXPERIMENT, clock=clock)
    executor = executor or FakeLoadExecutor(journal, clock=clock)

    def installed_script(namespace: str) -> str | None:
        if isinstance(installed, Exception):
            raise installed
        return scenario_script() if installed == "shipped" else installed

    runner_reads = {"count": 0}

    def exits(applied: AppliedExperiment) -> tuple[int | None, ...]:
        # The exit codes of the exited runner pods, scripted per tick; the
        # last entry repeats.
        assert runner_exits is not None
        value = runner_exits[min(runner_reads["count"], len(runner_exits) - 1)]
        runner_reads["count"] += 1
        if isinstance(value, Exception):
            raise value
        return value

    deps = LoadTestDeps(
        registry=registry,
        engine=PolicyEngine(config=config),
        gate=gate,
        executor=executor,
        metrics=metrics or LoadMetrics(),
        clock=clock,
        namespace_chaos_enabled=lambda namespace: chaos_enabled,
        concurrent_experiments=lambda namespace: concurrent,
        read_replicas=replica_script(replicas or [1]),
        incident_active=lambda namespace: incident,
        installed_script=installed_script,
        remote_write_url=REMOTE_WRITE if remote_write else None,
        runner_exits=None if runner_exits is None else exits,
    )
    return deps, executor, clock, gate
