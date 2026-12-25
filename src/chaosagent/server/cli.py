"""``chaosagent serve`` — the agent installed in the cluster.

It accepts runs over HTTP and executes them one at a time through the same
lifecycles as the CLI. Its client, ``chaosagent agent``, lives in
:mod:`chaosagent.server.agent_cli`.
"""

from __future__ import annotations

import argparse
import logging
import signal
import threading
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from chaosagent.domain.enums import EnvironmentTier, TargetKind
from chaosagent.domain.targets import CredentialRef, Target
from chaosagent.server.agent_cli import _env, _fail, _token, add_client_commands
from chaosagent.server.backend import AgentBackend, AgentConfig
from chaosagent.server.http import AgentApi, is_loopback, make_server
from chaosagent.server.runs import RunJournal, RunQueue

log = logging.getLogger("chaosagent.server")

_DEFAULT_LISTEN = "0.0.0.0:8080"  # noqa: S104 — a pod serves its Service; auth is mandatory
#: Seconds the agent gives a run to tear down on shutdown. Keep the pod's
#: terminationGracePeriodSeconds above this.
SHUTDOWN_GRACE_SECONDS = 45.0


# -- serve -----------------------------------------------------------------------


def _split_listen(value: str) -> tuple[str, int] | None:
    host, _, port = value.rpartition(":")
    host = host.strip("[]")
    if not host or not port.isdigit() or int(port) > 65535:
        return None
    return host, int(port)


def _target(args: argparse.Namespace) -> Target | str:
    """The cluster this agent serves, from flags or the environment."""
    environment = args.environment or _env("CHAOSAGENT_ENVIRONMENT")
    if environment is None:
        # No default on purpose: the tier is the autonomy boundary, and a
        # production cluster must never be treated as dev by omission.
        return (
            "the cluster's environment tier is required: pass --environment "
            "dev|staging|prod (or set CHAOSAGENT_ENVIRONMENT)"
        )
    namespaces = list(args.namespace or [])
    if not namespaces:
        namespaces = [
            name.strip()
            for name in (_env("CHAOSAGENT_NAMESPACES") or "").split(",")
            if name.strip()
        ]
    if not namespaces:
        return (
            "at least one namespace the agent may act in is required: pass "
            "--namespace (repeatable) or set CHAOSAGENT_NAMESPACES=a,b"
        )
    target_id = args.target_id or _env("CHAOSAGENT_TARGET_ID") or "in-cluster"
    try:
        return Target(
            id=target_id,
            name=args.target_name or _env("CHAOSAGENT_TARGET_NAME") or target_id,
            kind=TargetKind.KUBERNETES,
            environment=EnvironmentTier(environment),
            provider=args.provider or _env("CHAOSAGENT_PROVIDER") or "unknown",
            allowed_namespaces=namespaces,
            credential=CredentialRef(service_account="agent-experimenter"),
        )
    except (ValidationError, ValueError) as exc:
        return f"invalid target configuration: {exc}"


def _machines(args: argparse.Namespace, cluster: Target) -> Target | str | None:
    """The VM group this agent also serves: machines registered as
    PhysicalMachine objects in the given namespaces. None when none are given."""
    namespaces = list(args.machine_namespace or [])
    if not namespaces:
        namespaces = [
            name.strip()
            for name in (_env("CHAOSAGENT_MACHINE_NAMESPACES") or "").split(",")
            if name.strip()
        ]
    if not namespaces:
        return None
    overlap = sorted(set(namespaces) & set(cluster.allowed_namespaces))
    if overlap:
        return (
            f"{', '.join(overlap)} is listed both as a workload namespace and a machine "
            "namespace; a namespace holds one or the other"
        )
    target_id = args.machines_target_id or _env("CHAOSAGENT_MACHINES_TARGET_ID") or "vms"
    if target_id == cluster.id:
        return f"the VM group needs its own target id; {target_id!r} is the cluster's"
    try:
        return Target(
            id=target_id,
            name=f"VM group served by {cluster.id}",
            kind=TargetKind.VM_GROUP,
            # One agent, one tier: its VM group is judged as its cluster is.
            environment=cluster.environment,
            provider=args.machines_provider or _env("CHAOSAGENT_MACHINES_PROVIDER") or "unknown",
            allowed_namespaces=namespaces,
            credential=CredentialRef(service_account="agent-experimenter"),
        )
    except (ValidationError, ValueError) as exc:
        return f"invalid VM group configuration: {exc}"


def _sweep(backend: AgentBackend, namespaces: list[str]) -> list[str]:
    """Crash recovery: remove what a previous process left applied. Whatever
    was running then is recorded as interrupted, so nothing is resumed.
    Returns the namespaces that could not be swept, so a run interrupted there
    is not recorded as cleaned up."""
    unswept: list[str] = []
    for namespace in namespaces:
        try:
            removed = backend.sweep(namespace)
        except Exception as exc:  # noqa: BLE001 — a failed sweep must not stop the agent
            log.error(
                "could not sweep namespace %s for leftovers of an earlier run: %s "
                "(a leftover resource blocks new runs there until it is removed)",
                namespace,
                exc,
            )
            unswept.append(namespace)
            continue
        for name in removed:
            log.warning("removed leftover %s in namespace %s", name, namespace)
    return unswept


def cmd_serve(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    # One line per Prometheus query, several a second during a run, would bury
    # the run log; the queries are in the report.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    listen = _split_listen(args.listen or _env("CHAOSAGENT_LISTEN") or _DEFAULT_LISTEN)
    if listen is None:
        return _fail("--listen must be HOST:PORT")
    host, port = listen
    token = _token(args)
    if isinstance(token, int):
        return token
    if token is None and not is_loopback(host):
        return _fail(
            f"refusing to serve on {host} without an API token: this API can start "
            "faults and load. Pass --token-file (or set CHAOSAGENT_API_TOKEN), or "
            "bind to 127.0.0.1"
        )
    if (args.tls_cert is None) != (args.tls_key is None):
        return _fail("--tls-cert and --tls-key must be given together")
    target = _target(args)
    if isinstance(target, str):
        return _fail(target)
    machines = _machines(args, target)
    if isinstance(machines, str):
        return _fail(machines)

    config = AgentConfig(
        target=target,
        machines=machines,
        prometheus_url=args.prom_url or _env("CHAOSAGENT_PROMETHEUS_URL"),
        k6_remote_write_url=args.k6_remote_write_url or _env("CHAOSAGENT_K6_REMOTE_WRITE_URL"),
        k6_image=args.k6_image or _env("CHAOSAGENT_K6_IMAGE"),
        policy=args.policy,
        kubeconfig=args.kubeconfig,
        context=args.context,
    )
    backend = AgentBackend(config)
    data_dir = Path(args.data_dir or _env("CHAOSAGENT_DATA_DIR") or "/var/lib/chaosagent")
    try:
        journal = RunJournal(data_dir / "runs")
    except OSError as exc:
        return _fail(f"could not use data directory {data_dir}: {exc}")
    namespaces = [ns for served in backend.targets for ns in served.allowed_namespaces]
    unswept = _sweep(backend, namespaces)
    queue = RunQueue(backend, journal, unswept=unswept)
    api = AgentApi(queue, backend.info, token=token)
    try:
        server = make_server(api, host, port, tls_cert=args.tls_cert, tls_key=args.tls_key)
    except OSError as exc:
        return _fail(f"could not listen on {host}:{port}: {exc}")

    stop = threading.Event()

    def _on_signal(signum: int, frame: object) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    queue.start()
    threading.Thread(target=server.serve_forever, name="chaosagent-http", daemon=True).start()
    log.info(
        "chaosagent agent serving %s (%s) on %s://%s:%d; namespaces: %s%s",
        target.id,
        target.environment.value,
        "https" if args.tls_cert else "http",
        host,
        server.server_address[1],
        ", ".join(target.allowed_namespaces),
        ""
        if machines is None
        else f"; VM group {machines.id}: {', '.join(machines.allowed_namespaces)}",
    )
    stop.wait()
    log.info("shutting down: aborting any run in progress and tearing it down")
    queue.stop(timeout=SHUTDOWN_GRACE_SECONDS)
    server.shutdown()
    server.server_close()
    return 0


# -- parser ----------------------------------------------------------------------


def add_agent_commands(sub: Any) -> None:
    """Attach ``serve`` and ``agent`` to the top-level subparsers."""
    serve = sub.add_parser(
        "serve",
        help="run as the in-cluster agent: accept runs over HTTP and execute them",
    )
    serve.add_argument("--listen", help=f"HOST:PORT (default {_DEFAULT_LISTEN})")
    serve.add_argument(
        "--token-file",
        type=Path,
        help="file holding the API bearer token (or CHAOSAGENT_API_TOKEN)",
    )
    serve.add_argument("--data-dir", help="where run records are kept (CHAOSAGENT_DATA_DIR)")
    serve.add_argument("--target-id", help="id of this cluster (default: in-cluster)")
    serve.add_argument("--target-name", help="display name of this cluster")
    serve.add_argument(
        "--environment",
        choices=[tier.value for tier in EnvironmentTier],
        help="this cluster's tier — required; prod is never chaos-capable",
    )
    serve.add_argument(
        "--namespace",
        action="append",
        help="namespace the agent may act in (repeatable; or CHAOSAGENT_NAMESPACES=a,b)",
    )
    serve.add_argument("--provider", help="eks | aks | gke | kind | onprem")
    serve.add_argument(
        "--machine-namespace",
        action="append",
        help=(
            "namespace whose PhysicalMachine objects form this agent's VM group "
            "(repeatable; or CHAOSAGENT_MACHINE_NAMESPACES=a,b)"
        ),
    )
    serve.add_argument(
        "--machines-target-id",
        help="id specs use for the VM group (default: vms; or CHAOSAGENT_MACHINES_TARGET_ID)",
    )
    serve.add_argument(
        "--machines-provider",
        help="where the VMs run: aws | azure | gcp | onprem (or CHAOSAGENT_MACHINES_PROVIDER)",
    )
    serve.add_argument("--prom-url", help="Prometheus base URL (or CHAOSAGENT_PROMETHEUS_URL)")
    serve.add_argument(
        "--k6-remote-write-url",
        help="Prometheus remote-write URL for k6 metrics (or CHAOSAGENT_K6_REMOTE_WRITE_URL)",
    )
    serve.add_argument("--k6-image", help="k6 runner image override (or CHAOSAGENT_K6_IMAGE)")
    serve.add_argument("--policy", type=Path, default=None, help="policy config YAML")
    serve.add_argument("--kubeconfig", help="kubeconfig path (default: in-cluster credentials)")
    serve.add_argument("--context", help="kubeconfig context")
    serve.add_argument("--tls-cert", type=Path, help="serve TLS with this certificate chain")
    serve.add_argument("--tls-key", type=Path, help="private key for --tls-cert")
    serve.set_defaults(func=cmd_serve)

    add_client_commands(sub)
