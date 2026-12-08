"""The engine behind ``chaosagent loadtest``.

Exit codes mirror ``run`` and ``scale``:

    0  the profile ran (or stopped at autoscale as asked) without a breach
    2  policy/pre-flight denied
    3  stopped automatically on a breach — the breaking point is in the report
    1  operational error

Exit 3 is not a failed test run: finding the breaking point is often the point.
It is the same signal ``run`` gives for an auto-abort, so automation that wants
"must hold N users" can gate on exit 0.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml
from pydantic import ValidationError

from chaosagent.agents.intent import LoadTestPlanner, PlanFailure, plan_for_target, plan_loadtest
from chaosagent.agents.permission import PermissionGate, RunMode
from chaosagent.clock import Clock, SystemClock
from chaosagent.config import load_policy_config
from chaosagent.domain.actions import WorkloadRef
from chaosagent.execute import (
    ChaosMeshExecutor,
    build_experimenter_api,
    build_runner_exit_probe,
    build_scale_api,
    read_configmap_data,
    read_namespace_chaos_enabled,
)
from chaosagent.loadtest.lifecycle import run_loadtest_lifecycle
from chaosagent.loadtest.render import render_loadtest_text
from chaosagent.loadtest.report import LoadTestReport, build_loadtest_report
from chaosagent.loadtest.run import LoadTestDeps, LoadTestRun, LoadTestState
from chaosagent.loadtest.scenario import SCENARIO_CONFIGMAP, SCENARIO_FILE
from chaosagent.loadtest.spec import LoadTestSpec
from chaosagent.observe import PrometheusClient, make_incident_probe
from chaosagent.output import write_report
from chaosagent.policy import PolicyEngine
from chaosagent.registry import TargetRegistry

_DEFAULT_PROMETHEUS_URL = "http://localhost:9090"


@dataclass
class LoadTestSettings:
    """Everything `chaosagent loadtest` collected from the command line."""

    target_id: str
    store: Path | None = None
    spec_file: Path | None = None
    #: Plain-English question for the LLM planner, instead of a spec file.
    intent: str | None = None
    #: The namespace the planner is confined to on the --intent path.
    namespace: str | None = None
    model: str | None = None
    prometheus_url: str | None = None
    #: Cluster-internal Prometheus remote-write URL handed to k6 (it is used
    #: from inside the cluster, so it is usually not the --prom-url address).
    k6_remote_write_url: str | None = None
    #: k6 runner image override.
    k6_image: str | None = None
    kubeconfig: str | None = None
    context: str | None = None
    dry_run: bool = False
    output: Path | None = None
    policy: Path | None = None


@dataclass
class LoadTestRunnerDeps:
    """Injected dependency set — tests supply fakes, production builds live ones."""

    lifecycle: LoadTestDeps
    planner: LoadTestPlanner | None = None


def _error(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)


def load_spec(path: Path) -> LoadTestSpec | str:
    """Read a LoadTestSpec file (JSON, or YAML by extension); a string is the
    reason it could not be loaded."""
    path = Path(path)
    try:
        text = path.read_text()
        if path.suffix.lower() in (".yaml", ".yml"):
            return LoadTestSpec.model_validate(yaml.safe_load(text))
        return LoadTestSpec.model_validate_json(text)
    except (OSError, ValidationError, yaml.YAMLError) as exc:
        return f"could not load spec {path}: {exc}"


def build_loadtest_deps(
    settings: LoadTestSettings, registry: TargetRegistry, *, clock: Clock | None = None
) -> LoadTestDeps | str:
    """The live dependency set; a string is the reason it could not be built."""
    try:
        api = build_experimenter_api(kubeconfig=settings.kubeconfig, context=settings.context)
        scale_api = build_scale_api(kubeconfig=settings.kubeconfig, context=settings.context)
        runner_exits = build_runner_exit_probe(
            kubeconfig=settings.kubeconfig, context=settings.context
        )
    except ImportError:
        return (
            "the kubernetes client is required to run load tests; install the "
            "agent extra: uv sync --extra agent"
        )
    clock = clock or SystemClock()
    gate = PermissionGate(mode=RunMode.EXPERIMENT, clock=clock)
    executor = ChaosMeshExecutor(api, gate, clock=clock)
    metrics = PrometheusClient(
        settings.prometheus_url
        or os.environ.get("CHAOSAGENT_PROMETHEUS_URL")
        or _DEFAULT_PROMETHEUS_URL
    )

    def _chaos_enabled(namespace: str) -> bool:
        return read_namespace_chaos_enabled(
            namespace, kubeconfig=settings.kubeconfig, context=settings.context
        )

    def _installed_script(namespace: str) -> str | None:
        data = read_configmap_data(
            namespace, SCENARIO_CONFIGMAP, kubeconfig=settings.kubeconfig, context=settings.context
        )
        return None if data is None else data.get(SCENARIO_FILE, "")

    def _read_replicas(workload: WorkloadRef, namespace: str) -> int:
        return int(scale_api.read_scale(workload.kind, workload.name, namespace))

    return LoadTestDeps(
        registry=registry,
        engine=PolicyEngine(config=load_policy_config(settings.policy)),
        gate=gate,
        executor=executor,
        metrics=metrics,
        clock=clock,
        namespace_chaos_enabled=_chaos_enabled,
        concurrent_experiments=executor.count_running,
        read_replicas=_read_replicas,
        incident_active=make_incident_probe(metrics),
        installed_script=_installed_script,
        remote_write_url=(
            settings.k6_remote_write_url or os.environ.get("CHAOSAGENT_K6_REMOTE_WRITE_URL")
        ),
        runner_image=settings.k6_image or os.environ.get("CHAOSAGENT_K6_IMAGE"),
        runner_exits=runner_exits,
    )


def loadtest_exit_code(run: LoadTestRun) -> int:
    """Map a run record to its process exit code (0/2/3/1, see module docstring).

    Exit 2 is reserved for genuine denials (engine, admission, or unverifiable
    scope); operational PREFLIGHT failures — an unreachable API server, a
    missing scenario script — are exit 1 so automation retries or fixes the
    install instead of treating it as a verdict.
    """
    if run.state is LoadTestState.FAILED:
        if run.failed_from in (LoadTestState.PLAN, LoadTestState.PREFLIGHT):
            if run.preflight is not None and not run.preflight.allowed:
                return 2
            reason = run.failure_reason or ""
            # These prefixes are produced by chaosagent.loadtest.lifecycle.
            if reason.startswith("server-side dry-run denied") or "not registered" in reason:
                return 2
        return 1
    if run.breached:
        return 3
    return 0


def execute_loadtest(
    spec: LoadTestSpec, deps: LoadTestDeps, *, dry_run: bool = False
) -> tuple[LoadTestRun, LoadTestReport]:
    """Drive the lifecycle and score it — the part shared by the CLI and the
    in-cluster agent. Closes the Prometheus client it was handed."""
    metrics = deps.metrics
    try:
        run = run_loadtest_lifecycle(spec, deps, dry_run_only=dry_run)
    finally:
        if isinstance(metrics, PrometheusClient):
            metrics.close()
    return run, build_loadtest_report(run)


def _finish(run: LoadTestRun, report: LoadTestReport, settings: LoadTestSettings) -> int:
    if settings.dry_run and run.state is LoadTestState.DONE:
        # No load was generated, so a scored report would be misleading.
        print(
            f"pre-flight passed for {run.spec.title!r}: policy engine and "
            "server-side dry-run both admitted the load test; no load was generated"
        )
        return 0
    print(render_loadtest_text(report))
    code = loadtest_exit_code(run)
    if settings.output is not None and not write_report(
        settings.output, report.model_dump_json(indent=2)
    ):
        # The verdict stands; a clean run whose report was lost is still an error.
        return code or 1
    return code


def _resolve_spec(
    settings: LoadTestSettings, registry: TargetRegistry, planner: LoadTestPlanner | None
) -> LoadTestSpec | int:
    """Load the spec from file or plan it from intent; int is an exit code."""
    if settings.spec_file is not None:
        spec = load_spec(settings.spec_file)
        if isinstance(spec, str):
            _error(spec)
            return 1
        if settings.namespace is not None and settings.namespace != spec.namespace:
            _error(
                f"--namespace {settings.namespace!r} conflicts with the spec's "
                f"namespace {spec.namespace!r}"
            )
            return 1
        return spec
    if settings.intent is None:
        _error("loadtest requires --spec or --intent")
        return 1
    planned = plan_for_target(
        plan_loadtest,
        settings.intent,
        registry=registry,
        target_id=settings.target_id,
        namespace=settings.namespace,
        model=settings.model,
        policy=settings.policy,
        planner=planner,
    )
    if isinstance(planned, PlanFailure):
        _error(planned.reason)
        return planned.exit_code
    # The plan is the model's, so show it before anything is applied.
    print(f"planned load test:\n{planned.model_dump_json(indent=2, exclude_defaults=True)}")
    return planned


def run_loadtest(settings: LoadTestSettings, deps: LoadTestRunnerDeps | None = None) -> int:
    """Run one load test end to end and return the process exit code."""
    registry = deps.lifecycle.registry if deps is not None else TargetRegistry(settings.store)
    spec = _resolve_spec(settings, registry, deps.planner if deps is not None else None)
    if isinstance(spec, int):
        return spec
    if spec.target_id != settings.target_id:
        _error(f"spec targets {spec.target_id!r} but --target is {settings.target_id!r}")
        return 1
    if deps is not None:
        lifecycle_deps: LoadTestDeps | str = deps.lifecycle
    else:
        lifecycle_deps = build_loadtest_deps(settings, registry)
    if isinstance(lifecycle_deps, str):
        _error(lifecycle_deps)
        return 1
    run, report = execute_loadtest(spec, lifecycle_deps, dry_run=settings.dry_run)
    return _finish(run, report, settings)
