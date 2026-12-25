"""``chaosagent agent`` — the client for an installed agent.

``agent submit`` sends a spec to the agent, waits, prints the same report, and
exits with the same code as running the test locally would have — so a
pipeline can use either. ``agent plan`` designs a spec for the cluster the
agent serves from a plain-English request; nothing is submitted until you say.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from chaosagent.agents.intent import MODEL_ENV, PLAN_KINDS, PLANNERS
from chaosagent.domain.enums import EnvironmentTier, TargetKind
from chaosagent.domain.policy import PolicyConfig
from chaosagent.domain.targets import PROVIDER_FROM_RECORD, CredentialRef, Target
from chaosagent.output import write_report, write_text_file
from chaosagent.server.client import AgentClient, AgentClientError
from chaosagent.server.runs import RunKind

_DEFAULT_URL = "http://127.0.0.1:8080"


def _fail(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 1


def _env(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


def _token(args: argparse.Namespace) -> str | None | int:
    """The API token: ``--token-file`` wins, then ``CHAOSAGENT_API_TOKEN``. It
    is never taken from a flag value, so it never lands in a process list."""
    if args.token_file is not None:
        try:
            token = Path(args.token_file).read_text().strip()
        except OSError as exc:
            return _fail(f"could not read --token-file {args.token_file}: {exc}")
        if not token:
            return _fail(f"--token-file {args.token_file} is empty")
        return token
    return _env("CHAOSAGENT_API_TOKEN")


def _client(args: argparse.Namespace) -> AgentClient | int:
    token = _token(args)
    if isinstance(token, int):
        return token
    url = args.url or _env("CHAOSAGENT_AGENT_URL") or _DEFAULT_URL
    verify: bool | str = str(args.ca_cert) if args.ca_cert is not None else True
    return AgentClient(url, token, verify=verify)


def infer_kind(spec: dict[str, Any]) -> RunKind | None:
    """Which lifecycle a spec document is for, from the field only it has."""
    if "fault" in spec:
        return RunKind.EXPERIMENT
    if "journey" in spec or "profile" in spec:
        return RunKind.LOADTEST
    if "desired_replicas" in spec:
        return RunKind.CAPACITY
    return None


def _load_document(path: Path) -> dict[str, Any] | str:
    try:
        text = path.read_text()
        loaded = (
            yaml.safe_load(text) if path.suffix.lower() in (".yaml", ".yml") else json.loads(text)
        )
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return f"could not load spec {path}: {exc}"
    if not isinstance(loaded, dict):
        return f"spec {path} must be a JSON/YAML object"
    return loaded


def _exit_code(record: dict[str, Any]) -> int:
    code = record.get("exit_code")
    return code if isinstance(code, int) else 1


def _print_record(record: dict[str, Any]) -> None:
    if record.get("text"):
        print(record["text"])
    elif record.get("error"):
        print(f"run {record.get('id')} {record.get('status')}: {record['error']}")
    else:
        print(f"run {record.get('id')}: {record.get('status')}")


def _cmd_submit(args: argparse.Namespace) -> int:
    spec = _load_document(args.spec)
    if isinstance(spec, str):
        return _fail(spec)
    kind = RunKind(args.kind) if args.kind else infer_kind(spec)
    if kind is None:
        return _fail("could not tell what kind of spec this is; pass --kind")
    client = _client(args)
    if isinstance(client, int):
        return client
    with client:
        try:
            accepted = client.submit(kind, spec, dry_run=args.dry_run)
            run_id = str(accepted["id"])
            print(f"run {run_id} accepted ({kind.value}: {accepted.get('title')})", flush=True)
            if args.no_wait:
                return 0
            try:
                record = client.wait(
                    run_id,
                    poll_seconds=args.poll,
                    on_status=lambda status: print(f"  {status}", flush=True),
                )
            except KeyboardInterrupt:
                print(
                    f"\nstopped waiting; run {run_id} continues in the agent. "
                    f"Stop it with: chaosagent agent abort {run_id}",
                    file=sys.stderr,
                )
                return 130
        except AgentClientError as exc:
            return _fail(str(exc))
    _print_record(record)
    code = _exit_code(record)
    if (
        args.output is not None
        and record.get("report") is not None
        and not write_report(args.output, json.dumps(record["report"], indent=2))
    ):
        # The verdict stands; a clean run whose report was lost is still an error.
        return code or 1
    return code


def _cmd_runs(args: argparse.Namespace) -> int:
    client = _client(args)
    if isinstance(client, int):
        return client
    with client:
        try:
            runs = client.list(limit=args.limit)
        except AgentClientError as exc:
            return _fail(str(exc))
    for run in runs:
        code = run.get("exit_code")
        print(
            f"{run.get('id', ''):14} {run.get('kind', ''):11} {run.get('status', ''):12} "
            f"{'-' if code is None else code:>2}  "
            f"{run.get('summary') or run.get('error') or run.get('title') or ''}"
        )
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    client = _client(args)
    if isinstance(client, int):
        return client
    with client:
        try:
            record = client.get(args.run_id)
        except AgentClientError as exc:
            return _fail(str(exc))
    if args.json:
        print(json.dumps(record, indent=2))
    else:
        _print_record(record)
    return 0


def _cmd_abort(args: argparse.Namespace) -> int:
    client = _client(args)
    if isinstance(client, int):
        return client
    with client:
        try:
            record = client.abort(args.run_id)
        except AgentClientError as exc:
            return _fail(str(exc))
    print(f"run {record.get('id')}: abort requested (status: {record.get('status')})")
    return 0


def _cmd_info(args: argparse.Namespace) -> int:
    client = _client(args)
    if isinstance(client, int):
        return client
    with client:
        try:
            print(json.dumps(client.info(), indent=2))
        except AgentClientError as exc:
            return _fail(str(exc))
    return 0


def _target_from(described: object, kind: TargetKind) -> Target:
    if not isinstance(described, dict):
        raise ValueError("no target in its info")
    return Target.model_validate(
        {
            "id": described["id"],
            "name": described.get("name") or described["id"],
            "kind": TargetKind(described.get("kind") or kind.value),
            "environment": EnvironmentTier(described["environment"]),
            "provider": described.get("provider") or "unknown",
            "allowed_namespaces": list(described.get("namespaces") or []),
            "credential": CredentialRef(service_account="agent-experimenter"),
        },
        context=PROVIDER_FROM_RECORD,
    )


def _served_targets(info: dict[str, Any]) -> list[Target] | str:
    """The targets an agent's ``info`` describes — its cluster, then its VM
    group if it serves one — enough to scope a plan."""
    try:
        served = [_target_from(info.get("target"), TargetKind.KUBERNETES)]
        if info.get("machines") is not None:
            served.append(_target_from(info["machines"], TargetKind.VM_GROUP))
    except (KeyError, ValidationError, ValueError) as exc:
        return f"the agent did not describe its target usefully: {exc}"
    return served


def _served_policy(info: dict[str, Any]) -> PolicyConfig | None:
    """The caps the agent judges runs by, from its ``info``. None — the
    planner's local defaults — for an agent too old to say, or one whose caps
    this version cannot read."""
    described = info.get("policy")
    if not isinstance(described, dict):
        return None
    known = {name: value for name, value in described.items() if name in PolicyConfig.model_fields}
    try:
        return PolicyConfig.model_validate(known)
    except ValidationError:
        return None


def _cmd_plan(args: argparse.Namespace) -> int:
    """Design a spec for the cluster the agent serves; nothing is submitted."""
    client = _client(args)
    if isinstance(client, int):
        return client
    with client:
        try:
            info = client.info()
        except AgentClientError as exc:
            return _fail(str(exc))
    served = _served_targets(info)
    if isinstance(served, str):
        return _fail(served)
    # A namespace belongs to the cluster or to the VM group, never both, so it
    # picks the target: a plan in a machine namespace is a VM experiment.
    target = next((t for t in served if args.namespace in t.allowed_namespaces), None)
    if target is None:
        namespaces = [ns for t in served for ns in t.allowed_namespaces]
        print(
            f"error: namespace {args.namespace!r} is outside what the agent may act in: "
            f"{', '.join(namespaces)}",
            file=sys.stderr,
        )
        return 2
    planned = PLANNERS[args.kind](
        args.intent,
        target=target,
        namespace=args.namespace,
        model=args.model,
        policy=_served_policy(info),
    )
    if isinstance(planned, str):
        return _fail(planned)
    document = planned.model_dump_json(indent=2, exclude_defaults=True)
    if args.output is None:
        print(document)
        return 0
    problem = write_text_file(args.output, document + "\n")
    if problem is not None:
        # The plan cost a model call: print it rather than lose it.
        print(document)
        return _fail(problem)
    print(
        f"spec written to {args.output}; review it, then run:\n"
        f"  chaosagent agent submit --spec {args.output}"
    )
    return 0


# -- parser ----------------------------------------------------------------------


def add_client_commands(sub: Any) -> None:
    """Attach ``agent`` and its subcommands to the top-level subparsers."""
    agent = sub.add_parser("agent", help="talk to an installed agent (submit, runs, show, abort)")
    agent.add_argument("--url", help=f"agent base URL (or CHAOSAGENT_AGENT_URL; {_DEFAULT_URL})")
    agent.add_argument(
        "--token-file", type=Path, help="file holding the API token (or CHAOSAGENT_API_TOKEN)"
    )
    agent.add_argument("--ca-cert", type=Path, help="CA bundle for an agent serving private TLS")
    commands = agent.add_subparsers(dest="agent_command", required=True)

    submit = commands.add_parser("submit", help="send a spec to the agent and wait for the report")
    submit.add_argument("--spec", type=Path, required=True, help="spec file (JSON or YAML)")
    submit.add_argument(
        "--kind",
        choices=[kind.value for kind in RunKind],
        help="what the spec is (default: inferred from its fields)",
    )
    submit.add_argument("--dry-run", action="store_true", help="pre-flight only; apply nothing")
    submit.add_argument("--no-wait", action="store_true", help="return once it is accepted")
    submit.add_argument("--poll", type=float, default=2.0, help="seconds between status checks")
    submit.add_argument("--output", type=Path, help="write the report JSON here")
    submit.set_defaults(func=_cmd_submit)

    runs = commands.add_parser("runs", help="list recent runs, newest first")
    runs.add_argument("--limit", type=int, default=20)
    runs.set_defaults(func=_cmd_runs)

    show = commands.add_parser("show", help="print one run's report")
    show.add_argument("run_id")
    show.add_argument("--json", action="store_true", help="print the full record as JSON")
    show.set_defaults(func=_cmd_show)

    abort = commands.add_parser("abort", help="stop a run and tear down what it applied")
    abort.add_argument("run_id")
    abort.set_defaults(func=_cmd_abort)

    info = commands.add_parser("info", help="show what the agent serves and may act on")
    info.set_defaults(func=_cmd_info)

    plan = commands.add_parser(
        "plan",
        help="design a spec for the agent's cluster from a plain-English request",
    )
    plan.add_argument("--kind", required=True, choices=PLAN_KINDS, help="what to design")
    plan.add_argument("--namespace", required=True, help="namespace the plan is confined to")
    plan.add_argument("--intent", required=True, help="what you want to find out")
    plan.add_argument("--model", help=f"model the planner runs on (or {MODEL_ENV})")
    plan.add_argument("--output", type=Path, help="write the spec here instead of printing it")
    plan.set_defaults(func=_cmd_plan)
