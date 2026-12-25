"""How the agent executes a run — the three lifecycles behind one interface.

The agent adds no execution path of its own. A submitted spec goes through the
same code as ``chaosagent run`` / ``loadtest`` / ``scale``: registry -> policy
engine -> permission gate -> server-side dry-run -> executor, with the same
deterministic stop. The only differences are where the spec came from (an HTTP
request instead of a file) and whose clock the lifecycle sleeps on (one an
operator can abort).

The agent serves the cluster it is installed in and, optionally, one VM group:
machines running chaosd, registered as PhysicalMachine objects in namespaces of
that cluster. A VM fault is a Chaos Mesh CR like a pod fault, so it takes the
same path; only the composed kind differs.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ValidationError

from chaosagent import __version__
from chaosagent.agents.permission import PermissionGate, RunMode
from chaosagent.analyze import build_report, render_text
from chaosagent.capacity import (
    CapacityDeps,
    CapacitySpec,
    CapacityState,
    build_capacity_report,
    render_capacity_text,
    run_capacity_lifecycle,
)
from chaosagent.capacity.runner import CapacitySettings, build_capacity_deps, capacity_exit_code
from chaosagent.clock import Clock, SystemClock
from chaosagent.config import load_policy_config
from chaosagent.domain.targets import Target
from chaosagent.execute import ChaosMeshExecutor, build_experimenter_api
from chaosagent.experiment import ExperimentSpec, ExperimentState, LifecycleDeps, run_lifecycle
from chaosagent.experiment.runner import RunSettings, build_live_deps, exit_code
from chaosagent.loadtest import (
    LoadTestDeps,
    LoadTestSpec,
    LoadTestState,
    render_loadtest_text,
)
from chaosagent.loadtest.runner import (
    LoadTestSettings,
    build_loadtest_deps,
    execute_loadtest,
    loadtest_exit_code,
)
from chaosagent.observe import PrometheusClient
from chaosagent.registry import TargetRegistry
from chaosagent.server.runs import RunKind, RunOutcome, ValidatedSpec

_SPEC_MODELS: dict[RunKind, type[BaseModel]] = {
    RunKind.EXPERIMENT: ExperimentSpec,
    RunKind.LOADTEST: LoadTestSpec,
    RunKind.CAPACITY: CapacitySpec,
}

_DRY_RUN_PASSED = (
    "pre-flight passed: the policy engine and the server-side dry-run both "
    "admitted it; nothing was applied"
)


@dataclass(frozen=True)
class AgentConfig:
    """What one installed agent is allowed to act on, and how it observes."""

    #: The cluster this agent runs in, with its tier and namespace scope.
    target: Target
    #: The VM group this agent also serves, if any (same tier as the cluster).
    machines: Target | None = None
    prometheus_url: str | None = None
    #: Cluster-internal remote-write URL handed to k6 for load tests.
    k6_remote_write_url: str | None = None
    #: k6 image override (mirrored or air-gapped registries).
    k6_image: str | None = None
    policy: Path | None = None
    #: None in a pod: the mounted ServiceAccount is used.
    kubeconfig: str | None = None
    context: str | None = None


class DepsFactory(Protocol):
    """Builds one run's dependency set around the run's own clock."""

    def experiment(self, clock: Clock) -> LifecycleDeps: ...

    def loadtest(self, clock: Clock) -> LoadTestDeps: ...

    def capacity(self, clock: Clock) -> CapacityDeps: ...

    def sweep(self, namespace: str) -> list[str]:
        """Delete every chaosagent-managed fault and load resource left in the
        namespace; returns ``kind/name`` for each one removed."""
        ...


class LiveDepsFactory:
    """The real clients, built per run exactly as the CLI builds them."""

    def __init__(self, config: AgentConfig, registry: TargetRegistry) -> None:
        self._config = config
        self._registry = registry

    def experiment(self, clock: Clock) -> LifecycleDeps:
        config = self._config
        settings = RunSettings(
            target_id=config.target.id,
            prometheus_url=config.prometheus_url,
            kubeconfig=config.kubeconfig,
            context=config.context,
            policy=config.policy,
        )
        deps = build_live_deps(settings, self._registry, clock=clock)
        if isinstance(deps, int):
            raise RuntimeError("the kubernetes client is not installed in this agent")
        if config.k6_image is not None:
            deps.k6_image = config.k6_image
        return deps

    def loadtest(self, clock: Clock) -> LoadTestDeps:
        config = self._config
        settings = LoadTestSettings(
            target_id=config.target.id,
            prometheus_url=config.prometheus_url,
            k6_remote_write_url=config.k6_remote_write_url,
            k6_image=config.k6_image,
            kubeconfig=config.kubeconfig,
            context=config.context,
            policy=config.policy,
        )
        deps = build_loadtest_deps(settings, self._registry, clock=clock)
        if isinstance(deps, str):
            raise RuntimeError(deps)
        return deps

    def capacity(self, clock: Clock) -> CapacityDeps:
        config = self._config
        settings = CapacitySettings(
            target_id=config.target.id,
            prometheus_url=config.prometheus_url,
            kubeconfig=config.kubeconfig,
            context=config.context,
            policy=config.policy,
        )
        deps = build_capacity_deps(settings, self._registry, clock=clock)
        if isinstance(deps, int):
            raise RuntimeError("the kubernetes client is not installed in this agent")
        return deps

    def sweep(self, namespace: str) -> list[str]:
        clock = SystemClock()
        api = build_experimenter_api(
            kubeconfig=self._config.kubeconfig, context=self._config.context
        )
        gate = PermissionGate(mode=RunMode.EXPERIMENT, clock=clock)
        return ChaosMeshExecutor(api, gate, clock=clock).sweep(namespace)


def _describe(target: Target) -> dict[str, Any]:
    return {
        "id": target.id,
        "name": target.name,
        "kind": target.kind.value,
        "environment": target.environment.value,
        "provider": target.provider,
        "namespaces": list(target.allowed_namespaces),
    }


def _readable(exc: ValidationError) -> str:
    problems = []
    for error in exc.errors():
        where = ".".join(str(part) for part in error["loc"]) or "spec"
        problems.append(f"{where}: {error['msg']}")
    return "; ".join(problems)


def _close(metrics: object) -> None:
    if isinstance(metrics, PrometheusClient):
        metrics.close()


class AgentBackend:
    """The :class:`~chaosagent.server.runs.RunBackend` an installed agent uses."""

    def __init__(self, config: AgentConfig, factory: DepsFactory | None = None) -> None:
        self._config = config
        self._registry = TargetRegistry()
        for target in self.targets:
            self._registry.register(target)
        self._factory = factory or LiveDepsFactory(config, self._registry)

    @property
    def registry(self) -> TargetRegistry:
        return self._registry

    @property
    def targets(self) -> tuple[Target, ...]:
        """Every target this agent serves: its cluster, then its VM group."""
        machines = self._config.machines
        return (self._config.target,) if machines is None else (self._config.target, machines)

    def info(self) -> dict[str, Any]:
        """What this agent is and what it may touch — nothing secret."""
        machines = self._config.machines
        return {
            "version": __version__,
            "target": _describe(self._config.target),
            "machines": None if machines is None else _describe(machines),
            "kinds": [kind.value for kind in RunKind],
            "prometheus_url": self._config.prometheus_url,
            "k6_metrics_exported": self._config.k6_remote_write_url is not None,
            # The caps every run here is judged by, so `agent plan` designs
            # inside this agent's bounds rather than the planner's local ones.
            "policy": self._caps(),
        }

    def _caps(self) -> dict[str, Any] | None:
        try:
            return load_policy_config(self._config.policy).model_dump(mode="json")
        except Exception:  # noqa: BLE001 — a broken policy file fails each run loudly
            return None

    def sweep(self, namespace: str) -> list[str]:
        """Crash recovery — see :meth:`DepsFactory.sweep`. A capacity change is
        not swept: a replica count has no owner label to find it by, and one
        that was applied but not yet verified is reported on its run record."""
        return self._factory.sweep(namespace)

    # -- RunBackend ----------------------------------------------------------------

    def validate(self, kind: RunKind, spec: dict[str, Any]) -> ValidatedSpec:
        """Parse the spec. A spec may leave ``target_id`` out to mean the
        cluster; one that names a target this agent does not serve is refused.

        Scope (namespace, tier, caps) is deliberately *not* judged here: that
        is the policy engine's verdict, and it is recorded on the run.
        """
        if not isinstance(spec, dict):
            raise ValueError("spec must be a JSON object")
        target_id = self._config.target.id
        document = {**spec}
        document.setdefault("target_id", target_id)
        try:
            model = _SPEC_MODELS[kind].model_validate(document)
        except ValidationError as exc:
            raise ValueError(f"invalid {kind.value} spec: {_readable(exc)}") from None
        named = getattr(model, "target_id", None)
        served = [target.id for target in self.targets]
        if named not in served:
            raise ValueError(
                f"spec targets {named!r} but this agent serves {' and '.join(map(repr, served))}"
            )
        return ValidatedSpec(
            kind=kind,
            title=str(getattr(model, "title", kind.value)),
            namespace=str(getattr(model, "namespace", "")),
            model=model,
            document=model.model_dump(mode="json"),
        )

    def execute(self, spec: ValidatedSpec, *, dry_run: bool, clock: Clock) -> RunOutcome:
        runners: dict[RunKind, Callable[[Any, bool, Clock], RunOutcome]] = {
            RunKind.EXPERIMENT: self._experiment,
            RunKind.LOADTEST: self._loadtest,
            RunKind.CAPACITY: self._capacity,
        }
        return runners[spec.kind](spec.model, dry_run, clock)

    # -- one method per lifecycle --------------------------------------------------

    def _experiment(self, spec: ExperimentSpec, dry_run: bool, clock: Clock) -> RunOutcome:
        deps = self._factory.experiment(clock)
        try:
            run = run_lifecycle(spec, deps, dry_run_only=dry_run)
        finally:
            _close(deps.metrics)
        report = build_report(run)
        if dry_run and run.state is ExperimentState.DONE:
            summary = text = _DRY_RUN_PASSED
        else:
            text = render_text(report)
            if run.state is ExperimentState.FAILED:
                summary = run.failure_reason or "failed"
            elif run.aborted:
                summary = f"auto-aborted: {run.abort_reason}"
            else:
                summary = f"steady state held; resilience {report.resilience_score:.1f}/100"
        return RunOutcome(
            exit_code=exit_code(run),
            state=run.state.value,
            summary=summary,
            report=report.model_dump(mode="json"),
            text=text,
        )

    def _loadtest(self, spec: LoadTestSpec, dry_run: bool, clock: Clock) -> RunOutcome:
        run, report = execute_loadtest(spec, self._factory.loadtest(clock), dry_run=dry_run)
        if dry_run and run.state is LoadTestState.DONE:
            summary = text = _DRY_RUN_PASSED
        else:
            text = render_loadtest_text(report)
            failed = run.state is LoadTestState.FAILED
            summary = (run.failure_reason or "failed") if failed else report.answer
        return RunOutcome(
            exit_code=loadtest_exit_code(run),
            state=run.state.value,
            summary=summary,
            report=report.model_dump(mode="json"),
            text=text,
        )

    def _capacity(self, spec: CapacitySpec, dry_run: bool, clock: Clock) -> RunOutcome:
        deps = self._factory.capacity(clock)
        try:
            run = run_capacity_lifecycle(spec, deps, dry_run_only=dry_run)
        finally:
            _close(deps.metrics)
        report = build_capacity_report(run)
        if dry_run and run.state is CapacityState.DONE:
            summary = text = _DRY_RUN_PASSED
        else:
            text = render_capacity_text(report)
            if run.state is CapacityState.FAILED:
                summary = run.failure_reason or "failed"
            elif run.reverted:
                summary = f"auto-reverted: {run.revert_reason}"
            else:
                summary = (
                    f"{report.workload}: {report.previous_replicas} -> "
                    f"{report.desired_replicas} replicas, change kept"
                )
        return RunOutcome(
            exit_code=capacity_exit_code(run),
            state=run.state.value,
            summary=summary,
            report=report.model_dump(mode="json"),
            text=text,
        )
