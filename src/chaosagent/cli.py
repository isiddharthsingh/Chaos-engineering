"""CLI: register/list targets, pre-flight policy checks, and autonomous runs.

`register`/`list`/`check` exercise the guardrail spine without a cluster;
`run` drives one experiment end to end (spec file or LLM intent) on the rig;
`recommend` prints a bounded, read-only capacity recommendation; `scale`
drives one replica change through the capacity lifecycle (verify or
auto-revert); `loadtest` ramps simulated users against a workload to find how
many it holds before it scales or breaks; `plan` turns a plain-English request
into a spec for any of those without running it; `serve` runs all of that as
an agent installed in the cluster, and `agent` submits tests to it.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
from pathlib import Path

from chaosagent.agents.intent import (
    MODEL_ENV,
    PLAN_KINDS,
    PLANNERS,
    PlanFailure,
    plan_for_target,
)
from chaosagent.agents.permission import PermissionGate, RunMode
from chaosagent.capacity.runner import CapacitySettings, run_recommend, run_scale
from chaosagent.config import load_policy_config
from chaosagent.domain.actions import ProposedAction
from chaosagent.domain.enums import EnvironmentTier
from chaosagent.domain.targets import _SLUG_RE, Target
from chaosagent.execute import ChaosMeshExecutor, build_experimenter_api
from chaosagent.experiment.runner import RunSettings, run_experiment
from chaosagent.experiment.schedule import SuiteSettings, run_suite_command
from chaosagent.loadtest.runner import LoadTestSettings, run_loadtest
from chaosagent.loadtest.scenario import render_scenario_configmap
from chaosagent.output import write_text_file
from chaosagent.policy import PolicyEngine
from chaosagent.registry import TargetNotFoundError, TargetRegistry
from chaosagent.resolve import ContextConflictError, resolve_action, resolve_kube_context
from chaosagent.server.cli import add_agent_commands

_DEFAULT_STORE = Path.home() / ".chaosagent" / "targets.json"


def _registry(args: argparse.Namespace) -> TargetRegistry:
    return TargetRegistry(path=args.store)


def _context(args: argparse.Namespace) -> str | None:
    """``--context``, else the context ``--target`` is registered with. A
    ``--context`` that disagrees raises :class:`ContextConflictError`."""
    requested: str | None = args.context
    try:
        target = _registry(args).get(args.target)
    except TargetNotFoundError:
        return requested  # the runner reports the unregistered target
    return resolve_kube_context(target, requested)


def _cmd_register(args: argparse.Namespace) -> int:
    target = Target.model_validate_json(Path(args.file).read_text())
    _registry(args).register(target, overwrite=args.overwrite)
    print(f"registered {target.id} ({target.kind.value}, {target.environment.value})")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    env = EnvironmentTier(args.env) if args.env else None
    for target in _registry(args).list(environment=env):
        flag = "chaos-capable" if target.is_chaos_capable else "observe-only"
        print(
            f"{target.id:20} {target.kind.value:14} {target.environment.value:8} {flag:14} "
            f"{target.provider:8} {target.kube_context or '-'}"
        )
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    action = ProposedAction.model_validate_json(Path(args.file).read_text())
    # Resolve environment/kind/scope from the registered target — never trust the
    # environment declared in the action file. An unregistered target cannot be
    # scoped, so it is refused.
    try:
        target = _registry(args).get(action.target_id)
    except TargetNotFoundError:
        reason = f"target {action.target_id!r} is not registered; cannot verify scope"
        print(json.dumps({"allowed": False, "reason": reason}, indent=2))
        return 2
    action = resolve_action(action, target)
    engine = PolicyEngine(config=load_policy_config(args.policy))
    decision = engine.evaluate(action)
    print(json.dumps({"allowed": decision.allowed, "reason": decision.reason()}, indent=2))
    return 0 if decision.allowed else 2


def _cmd_run(args: argparse.Namespace) -> int:
    settings = RunSettings(
        target_id=args.target,
        store=args.store,
        spec_file=args.spec,
        intent=args.intent,
        namespace=args.namespace,
        prometheus_url=args.prom_url,
        kubeconfig=args.kubeconfig,
        context=_context(args),
        interval_seconds=args.interval,
        baseline_seconds=args.baseline,
        recovery_seconds=args.recovery,
        dry_run=args.dry_run,
        output=args.output,
        policy=args.policy,
        model=args.model,
    )
    return run_experiment(settings)


def _cmd_suite(args: argparse.Namespace) -> int:
    settings = SuiteSettings(
        target_id=args.target,
        spec_file=args.spec,
        store=args.store,
        prometheus_url=args.prom_url,
        kubeconfig=args.kubeconfig,
        context=_context(args),
        continue_on_abort=args.continue_on_abort,
        output=args.output,
        policy=args.policy,
    )
    return run_suite_command(settings)


def _cmd_recommend(args: argparse.Namespace) -> int:
    settings = CapacitySettings(
        target_id=args.target,
        store=args.store,
        namespace=args.namespace,
        workload=args.workload,
        target_utilization=args.target_utilization,
        lookback_minutes=args.lookback,
        prometheus_url=args.prom_url,
        opencost_url=args.opencost_url,
        kubeconfig=args.kubeconfig,
        context=_context(args),
        output=args.output,
        policy=args.policy,
    )
    return run_recommend(settings)


def _cmd_scale(args: argparse.Namespace) -> int:
    settings = CapacitySettings(
        target_id=args.target,
        store=args.store,
        spec_file=args.spec,
        intent=args.intent,
        namespace=args.namespace,
        model=args.model,
        prometheus_url=args.prom_url,
        kubeconfig=args.kubeconfig,
        context=_context(args),
        dry_run=args.dry_run,
        output=args.output,
        policy=args.policy,
    )
    return run_scale(settings)


def _cmd_loadtest(args: argparse.Namespace) -> int:
    settings = LoadTestSettings(
        target_id=args.target,
        store=args.store,
        spec_file=args.spec,
        intent=args.intent,
        namespace=args.namespace,
        model=args.model,
        prometheus_url=args.prom_url,
        k6_remote_write_url=args.k6_remote_write_url,
        k6_image=args.k6_image,
        kubeconfig=args.kubeconfig,
        context=_context(args),
        dry_run=args.dry_run,
        output=args.output,
        policy=args.policy,
    )
    return run_loadtest(settings)


def _cmd_plan(args: argparse.Namespace) -> int:
    """Design a spec from plain English and print it; nothing is run."""
    planned = plan_for_target(
        PLANNERS[args.kind],
        args.intent,
        registry=_registry(args),
        target_id=args.target,
        namespace=args.namespace,
        model=args.model,
        policy=args.policy,
    )
    if isinstance(planned, PlanFailure):
        print(f"error: {planned.reason}", file=sys.stderr)
        return planned.exit_code
    document = planned.model_dump_json(indent=2, exclude_defaults=True)
    if args.output is None:
        print(document)
        return 0
    problem = write_text_file(args.output, document + "\n")
    if problem is not None:
        # The plan cost a model call: print it rather than lose it.
        print(document)
        print(f"error: {problem}", file=sys.stderr)
        return 1
    command = {"experiment": "run", "loadtest": "loadtest", "capacity": "scale"}[args.kind]
    print(
        f"spec written to {args.output}; review it, then run:\n"
        f"  chaosagent {command} --target {args.target} --spec {args.output}"
    )
    return 0


def _add_intent_flags(parser: argparse.ArgumentParser, source: argparse._ArgumentGroup) -> None:
    source.add_argument(
        "--intent", help="plain-English request for the LLM planner (needs the agent extra)"
    )
    parser.add_argument("--namespace", help="namespace the --intent planner is confined to")
    parser.add_argument(
        "--model", help=f"model the --intent planner runs on (or {MODEL_ENV})"
    )


def _cmd_loadtest_script(args: argparse.Namespace) -> int:
    if not _SLUG_RE.match(args.namespace):
        print(
            f"error: --namespace {args.namespace!r} must be a DNS label "
            "(lowercase alphanumeric and '-')",
            file=sys.stderr,
        )
        return 1
    print(render_scenario_configmap(args.namespace), end="")
    return 0


def _cmd_sweep(args: argparse.Namespace) -> int:
    """Remove chaosagent-managed faults and load a killed process left behind."""
    try:
        target = _registry(args).get(args.target)
    except TargetNotFoundError:
        print(f"error: target {args.target!r} is not registered", file=sys.stderr)
        return 1
    namespaces = args.namespace or list(target.allowed_namespaces)
    outside = sorted(set(namespaces) - set(target.allowed_namespaces))
    if outside:
        print(
            f"error: {', '.join(outside)} is outside the namespaces target "
            f"{target.id!r} is scoped to",
            file=sys.stderr,
        )
        return 2
    try:
        api = build_experimenter_api(
            kubeconfig=args.kubeconfig, context=resolve_kube_context(target, args.context)
        )
    except ImportError:
        print(
            "error: the kubernetes client is required; install the agent extra: "
            "uv sync --extra agent",
            file=sys.stderr,
        )
        return 1
    executor = ChaosMeshExecutor(api, PermissionGate(mode=RunMode.EXPERIMENT))
    failed = False
    for namespace in namespaces:
        try:
            removed = executor.sweep(namespace)
        except Exception as exc:  # noqa: BLE001 — report every namespace, then fail
            print(f"error: could not sweep {namespace}: {exc}", file=sys.stderr)
            failed = True
            continue
        for name in removed:
            print(f"removed {name} in {namespace}")
        if not removed:
            print(f"nothing to remove in {namespace}")
    return 1 if failed else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="chaosagent", description=__doc__)
    parser.add_argument("--store", type=Path, default=_DEFAULT_STORE, help="target store path")
    sub = parser.add_subparsers(dest="command", required=True)

    reg = sub.add_parser("register", help="register a target from a JSON file")
    reg.add_argument("file", help="path to a Target JSON document")
    reg.add_argument("--overwrite", action="store_true")
    reg.set_defaults(func=_cmd_register)

    lst = sub.add_parser("list", help="list registered targets")
    lst.add_argument("--env", choices=[e.value for e in EnvironmentTier])
    lst.set_defaults(func=_cmd_list)

    chk = sub.add_parser("check", help="run the pre-flight policy check on an action")
    chk.add_argument("file", help="path to a ProposedAction JSON document")
    chk.add_argument("--policy", type=Path, default=None, help="policy config YAML")
    chk.set_defaults(func=_cmd_check)

    run = sub.add_parser(
        "run",
        help="run one autonomous chaos experiment (plan -> inject -> observe -> report)",
    )
    run.add_argument("--target", required=True, help="registered target id")
    source = run.add_mutually_exclusive_group(required=True)
    source.add_argument("--spec", type=Path, help="path to an ExperimentSpec JSON document")
    _add_intent_flags(run, source)
    run.add_argument("--prom-url", help="Prometheus base URL (or CHAOSAGENT_PROMETHEUS_URL)")
    run.add_argument("--kubeconfig", help="kubeconfig path (default: standard discovery)")
    run.add_argument("--context", help="kubeconfig context")
    run.add_argument("--interval", type=float, help="observe interval seconds override")
    run.add_argument("--baseline", type=int, help="baseline window seconds override")
    run.add_argument("--recovery", type=int, help="recovery window seconds override")
    run.add_argument(
        "--dry-run",
        action="store_true",
        help="stop after pre-flight (engine + server-side dry-run); inject nothing",
    )
    run.add_argument("--output", type=Path, help="write the report JSON here")
    run.add_argument("--policy", type=Path, default=None, help="policy config YAML")
    run.set_defaults(func=_cmd_run)

    suite = sub.add_parser(
        "suite",
        help="run a GameDay suite (ordered experiments, sequential, stop on abort)",
    )
    suite.add_argument("--target", required=True, help="registered target id")
    suite.add_argument("--spec", type=Path, required=True, help="path to a SuiteSpec JSON document")
    suite.add_argument(
        "--continue-on-abort",
        action="store_true",
        help="keep running after an aborted or errored experiment (default: stop)",
    )
    suite.add_argument("--prom-url", help="Prometheus base URL (or CHAOSAGENT_PROMETHEUS_URL)")
    suite.add_argument("--kubeconfig", help="kubeconfig path (default: standard discovery)")
    suite.add_argument("--context", help="kubeconfig context")
    suite.add_argument("--output", type=Path, help="write the aggregate report JSON here")
    suite.add_argument("--policy", type=Path, default=None, help="policy config YAML")
    suite.set_defaults(func=_cmd_suite)

    rec = sub.add_parser(
        "recommend",
        help="recommend a bounded replica change from utilization signals (read-only)",
    )
    rec.add_argument("--target", required=True, help="registered target id")
    rec.add_argument("--namespace", required=True, help="namespace of the workload")
    rec.add_argument(
        "--workload", required=True, help="deployment/<name> or statefulset/<name>"
    )
    rec.add_argument(
        "--target-utilization",
        type=float,
        default=0.6,
        help="utilization the sizing aims for (default: 0.6)",
    )
    rec.add_argument(
        "--lookback", type=int, default=60, help="signal lookback window in minutes"
    )
    rec.add_argument("--prom-url", help="Prometheus base URL (or CHAOSAGENT_PROMETHEUS_URL)")
    rec.add_argument(
        "--opencost-url",
        help="OpenCost base URL (or CHAOSAGENT_OPENCOST_URL); enables the cost signal",
    )
    rec.add_argument("--kubeconfig", help="kubeconfig path for the VPA signal read")
    rec.add_argument("--context", help="kubeconfig context for the VPA signal read")
    rec.add_argument("--output", type=Path, help="write the recommendation JSON here")
    rec.add_argument("--policy", type=Path, default=None, help="policy config YAML")
    rec.set_defaults(func=_cmd_recommend)

    scale = sub.add_parser(
        "scale",
        help="apply one bounded replica change (baseline -> apply -> verify or auto-revert)",
    )
    scale.add_argument("--target", required=True, help="registered target id")
    scale_source = scale.add_mutually_exclusive_group(required=True)
    scale_source.add_argument("--spec", type=Path, help="path to a CapacitySpec JSON document")
    _add_intent_flags(scale, scale_source)
    scale.add_argument("--prom-url", help="Prometheus base URL (or CHAOSAGENT_PROMETHEUS_URL)")
    scale.add_argument("--kubeconfig", help="kubeconfig path (default: standard discovery)")
    scale.add_argument("--context", help="kubeconfig context")
    scale.add_argument(
        "--dry-run",
        action="store_true",
        help="stop after pre-flight (engine + server-side dry-run); change nothing",
    )
    scale.add_argument("--output", type=Path, help="write the report JSON here")
    scale.add_argument("--policy", type=Path, default=None, help="policy config YAML")
    scale.set_defaults(func=_cmd_scale)

    load = sub.add_parser(
        "loadtest",
        help="ramp simulated users at a workload to find where it scales or breaks",
    )
    load.add_argument("--target", required=True, help="registered target id")
    load_source = load.add_mutually_exclusive_group(required=True)
    load_source.add_argument("--spec", type=Path, help="path to a LoadTestSpec (JSON or YAML)")
    _add_intent_flags(load, load_source)
    load.add_argument("--prom-url", help="Prometheus base URL (or CHAOSAGENT_PROMETHEUS_URL)")
    load.add_argument(
        "--k6-remote-write-url",
        help=(
            "cluster-internal Prometheus remote-write URL k6 exports its metrics to "
            "(or CHAOSAGENT_K6_REMOTE_WRITE_URL); fills the per-step latency columns"
        ),
    )
    load.add_argument(
        "--k6-image", help="k6 runner image override (or CHAOSAGENT_K6_IMAGE)"
    )
    load.add_argument("--kubeconfig", help="kubeconfig path (default: standard discovery)")
    load.add_argument("--context", help="kubeconfig context")
    load.add_argument(
        "--dry-run",
        action="store_true",
        help="stop after pre-flight (engine + server-side dry-run); generate no load",
    )
    load.add_argument("--output", type=Path, help="write the report JSON here")
    load.add_argument("--policy", type=Path, default=None, help="policy config YAML")
    load.set_defaults(func=_cmd_loadtest)

    plan = sub.add_parser(
        "plan",
        help="design a spec from a plain-English request and print it (runs nothing)",
    )
    plan.add_argument("--kind", required=True, choices=PLAN_KINDS, help="what to design")
    plan.add_argument("--target", required=True, help="registered target id")
    plan.add_argument("--namespace", required=True, help="namespace the plan is confined to")
    plan.add_argument("--intent", required=True, help="what you want to find out")
    plan.add_argument("--model", help=f"model the planner runs on (or {MODEL_ENV})")
    plan.add_argument("--output", type=Path, help="write the spec here instead of printing it")
    plan.add_argument(
        "--policy", type=Path, default=None, help="policy config YAML whose caps the plan must fit"
    )
    plan.set_defaults(func=_cmd_plan)

    script = sub.add_parser(
        "loadtest-script",
        help="print the k6 scenario ConfigMap to install in a namespace (kubectl apply -f -)",
    )
    script.add_argument("--namespace", required=True, help="namespace to install it in")
    script.set_defaults(func=_cmd_loadtest_script)

    sweep = sub.add_parser(
        "sweep",
        help="remove faults and load a killed chaosagent process left in a namespace",
    )
    sweep.add_argument("--target", required=True, help="registered target id")
    sweep.add_argument(
        "--namespace",
        action="append",
        help="namespace to sweep (repeatable; default: every namespace the target allows)",
    )
    sweep.add_argument("--kubeconfig", help="kubeconfig path (default: standard discovery)")
    sweep.add_argument("--context", help="kubeconfig context")
    sweep.set_defaults(func=_cmd_sweep)

    add_agent_commands(sub)
    return parser


def _terminate(signum: int, frame: object) -> None:
    raise SystemExit(128 + signum)


def _dispatch(args: argparse.Namespace) -> int:
    try:
        return int(args.func(args))
    except ContextConflictError as exc:
        # A refusal, like a policy denial: the run would land on a cluster the
        # target's tier and scope were not registered for.
        print(f"error: {exc}", file=sys.stderr)
        return 2


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # SIGTERM (a CI job cancelled, a pod evicted) must unwind the stack the way
    # Ctrl-C does, so a lifecycle with a fault or load applied tears it down
    # instead of dying with it in place. `serve` installs its own handler.
    try:
        previous = signal.signal(signal.SIGTERM, _terminate)
    except ValueError:  # not the main thread: the embedding program owns signals
        return _dispatch(args)
    try:
        return _dispatch(args)
    finally:
        signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    sys.exit(main())
