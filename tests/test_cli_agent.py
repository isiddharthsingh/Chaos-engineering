"""`chaosagent serve` and `chaosagent agent`: wiring, refusals and exit codes."""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import yaml

from chaosagent import cli
from chaosagent.domain.enums import EnvironmentTier
from chaosagent.server import AgentApi, RunKind, RunQueue, make_server
from chaosagent.server.agent_cli import infer_kind
from chaosagent.server.cli import _split_listen, _target
from server_rig import (
    TOKEN,
    FakeBackend,
    capacity_document,
    experiment_document,
    finished,
    loadtest_document,
    make_queue,
    spec,
)

_SRC = Path(__file__).resolve().parents[1] / "src"
_ENV_VARS = (
    "CHAOSAGENT_API_TOKEN",
    "CHAOSAGENT_AGENT_URL",
    "CHAOSAGENT_ENVIRONMENT",
    "CHAOSAGENT_NAMESPACES",
    "CHAOSAGENT_TARGET_ID",
    "CHAOSAGENT_TARGET_NAME",
    "CHAOSAGENT_PROVIDER",
    "CHAOSAGENT_LISTEN",
    "CHAOSAGENT_DATA_DIR",
)


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)


# -- serve: what it refuses to start with -------------------------------------------


def _serve(*args: str) -> int:
    return cli.main(["serve", *args])


def test_serve_refuses_a_public_address_without_a_token(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = _serve("--listen", "0.0.0.0:8080", "--environment", "dev", "--namespace", "boutique")
    assert code == 1
    error = capsys.readouterr().err
    assert "refusing to serve on 0.0.0.0 without an API token" in error
    assert "can start faults and load" in error


def test_serve_requires_the_environment_tier(capsys: pytest.CaptureFixture[str]) -> None:
    # No default: a production cluster must never be treated as dev by omission.
    assert _serve("--listen", "127.0.0.1:0", "--namespace", "boutique") == 1
    assert "environment tier is required" in capsys.readouterr().err


def test_serve_requires_a_namespace_scope(capsys: pytest.CaptureFixture[str]) -> None:
    assert _serve("--listen", "127.0.0.1:0", "--environment", "dev") == 1
    assert "at least one namespace" in capsys.readouterr().err


@pytest.mark.parametrize("listen", ["8080", "host:", ":8080", "host:http", "host:70000"])
def test_serve_rejects_a_malformed_listen_address(
    listen: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _serve("--listen", listen, "--environment", "dev", "--namespace", "b") == 1
    assert "--listen must be HOST:PORT" in capsys.readouterr().err


def test_serve_requires_cert_and_key_together(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = _serve(
        "--listen", "127.0.0.1:0", "--environment", "dev", "--namespace", "b",
        "--tls-cert", str(tmp_path / "tls.crt"),
    )  # fmt: skip
    assert code == 1
    assert "--tls-cert and --tls-key must be given together" in capsys.readouterr().err


def test_serve_rejects_an_unreadable_or_empty_token_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = ["--listen", "127.0.0.1:0", "--environment", "dev", "--namespace", "b"]
    assert _serve(*base, "--token-file", str(tmp_path / "missing")) == 1
    assert "could not read --token-file" in capsys.readouterr().err
    empty = tmp_path / "empty"
    empty.write_text("\n")
    assert _serve(*base, "--token-file", str(empty)) == 1
    assert "is empty" in capsys.readouterr().err


def test_listen_addresses_parse() -> None:
    assert _split_listen("0.0.0.0:8080") == ("0.0.0.0", 8080)  # noqa: S104
    assert _split_listen("[::1]:9000") == ("::1", 9000)


def _serve_args(*args: str) -> argparse.Namespace:
    return cli.build_parser().parse_args(["serve", *args])


def test_the_target_comes_from_flags() -> None:
    target = _target(
        _serve_args(
            "--environment", "staging", "--namespace", "shop", "--namespace", "checkout",
            "--target-id", "staging-eks", "--target-name", "Staging EKS", "--provider", "eks",
        )  # fmt: skip
    )
    assert not isinstance(target, str)
    assert target.id == "staging-eks" and target.name == "Staging EKS"
    assert target.environment is EnvironmentTier.STAGING and target.provider == "eks"
    assert target.allowed_namespaces == ["shop", "checkout"]
    # Writes are made as the experimenter tier, exactly as from the CLI.
    assert target.credential.service_account == "agent-experimenter"


def test_the_target_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHAOSAGENT_ENVIRONMENT", "dev")
    monkeypatch.setenv("CHAOSAGENT_NAMESPACES", "shop, checkout ,")
    monkeypatch.setenv("CHAOSAGENT_TARGET_ID", "dev-gke")
    target = _target(_serve_args())
    assert not isinstance(target, str)
    assert target.id == "dev-gke" and target.allowed_namespaces == ["shop", "checkout"]


def test_an_invalid_target_is_explained() -> None:
    message = _target(_serve_args("--environment", "dev", "--namespace", "Not_A_Label"))
    assert isinstance(message, str) and "invalid target configuration" in message
    assert "unknown" not in _serve_args("--environment", "dev").environment


def test_a_prod_agent_can_be_installed_but_is_not_chaos_capable() -> None:
    target = _target(_serve_args("--environment", "prod", "--namespace", "shop"))
    assert not isinstance(target, str) and not target.is_chaos_capable


# -- serve: the real process --------------------------------------------------------


def test_the_served_process_answers_and_stops_cleanly_on_sigterm(tmp_path: Path) -> None:
    environment = {**os.environ, "PYTHONPATH": str(_SRC), "PYTHONUNBUFFERED": "1"}
    for name in _ENV_VARS:
        environment.pop(name, None)
    process = subprocess.Popen(  # noqa: S603 — our own module, fixed arguments
        [
            sys.executable, "-m", "chaosagent.cli", "serve",
            "--listen", "127.0.0.1:0", "--environment", "dev", "--namespace", "boutique",
            "--data-dir", str(tmp_path / "data"),
            # No cluster here: the startup sweep fails, is logged, and must not
            # stop the agent from serving.
            "--kubeconfig", str(tmp_path / "no-such-kubeconfig"),
        ],  # fmt: skip
        stderr=subprocess.PIPE,
        text=True,
        env=environment,
    )
    try:
        assert process.stderr is not None
        port = None
        lines = []
        deadline = time.monotonic() + 30
        while port is None and time.monotonic() < deadline:
            line = process.stderr.readline()
            if not line:
                break
            lines.append(line)
            match = re.search(r"on http://127\.0\.0\.1:(\d+); namespaces: boutique", line)
            if match:
                port = int(match.group(1))
        assert port, f"the agent did not start: {''.join(lines)}"
        assert any("could not sweep namespace boutique" in line for line in lines)

        base = f"http://127.0.0.1:{port}"
        assert httpx.get(f"{base}/healthz").text == "ok\n"
        assert httpx.get(f"{base}/readyz").status_code == 200
        info = httpx.get(f"{base}/api/v1/info").json()
        assert info["target"]["environment"] == "dev"
        assert info["target"]["namespaces"] == ["boutique"]
        assert info["queue"] == {"queued": 0, "running": 0, "total": 0}

        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=15) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    assert (tmp_path / "data" / "runs").is_dir()


# -- agent: the client commands -----------------------------------------------------


@pytest.fixture
def agent(tmp_path: Path) -> Iterator[tuple[list[str], RunQueue, FakeBackend]]:
    queue, backend = make_queue(tmp_path)
    queue.start()
    server = make_server(AgentApi(queue, lambda: {"version": "test"}, token=TOKEN), "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN + "\n")
    base = ["agent", "--url", f"http://127.0.0.1:{server.server_address[1]}"]
    yield [*base, "--token-file", str(token_file)], queue, backend
    backend.release.set()
    queue.stop(timeout=5)
    server.shutdown()
    server.server_close()


def _write(tmp_path: Path, document: dict[str, object], name: str = "spec.json") -> Path:
    path = tmp_path / name
    as_yaml = name.endswith((".yaml", ".yml"))
    path.write_text(yaml.safe_dump(document) if as_yaml else json.dumps(document))
    return path


def test_submit_waits_prints_the_report_and_exits_with_the_runs_code(
    agent: tuple[list[str], RunQueue, FakeBackend],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base, queue, _ = agent
    spec_file = _write(tmp_path, spec("frontend ramp", exit_code=3, profile={}))
    output = tmp_path / "report.json"

    code = cli.main([*base, "submit", "--spec", str(spec_file), "--poll", "0.01",
                     "--output", str(output)])  # fmt: skip

    out = capsys.readouterr().out
    assert code == 3, "the breaking point was found: same exit code as `chaosagent loadtest`"
    assert "accepted (loadtest: frontend ramp)" in out
    assert "report for frontend ramp" in out and "  finished" in out
    assert json.loads(output.read_text()) == {"title": "frontend ramp"}
    assert queue.list()[0].kind is RunKind.LOADTEST


def test_submit_reads_yaml_and_takes_an_explicit_kind(
    agent: tuple[list[str], RunQueue, FakeBackend], tmp_path: Path
) -> None:
    base, queue, backend = agent
    spec_file = _write(tmp_path, spec("from yaml"), "spec.yaml")
    code = cli.main([*base, "submit", "--spec", str(spec_file), "--kind", "capacity",
                     "--dry-run", "--poll", "0.01"])  # fmt: skip
    assert code == 0
    assert queue.list()[0].kind is RunKind.CAPACITY and backend.dry_runs == [True]


def test_submit_no_wait_returns_once_accepted(
    agent: tuple[list[str], RunQueue, FakeBackend],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base, queue, backend = agent
    spec_file = _write(tmp_path, spec("slow", behaviour="block", fault={}))
    assert cli.main([*base, "submit", "--spec", str(spec_file), "--no-wait"]) == 0
    assert "accepted (experiment: slow)" in capsys.readouterr().out
    assert backend.started.wait(5) and not queue.list()[0].status.is_terminal


def test_submit_needs_a_kind_it_can_tell(
    agent: tuple[list[str], RunQueue, FakeBackend],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base, queue, _ = agent
    assert cli.main([*base, "submit", "--spec", str(_write(tmp_path, spec()))]) == 1
    assert "pass --kind" in capsys.readouterr().err
    assert queue.list() == []


def test_submit_reports_a_refused_spec_and_an_unreadable_file(
    agent: tuple[list[str], RunQueue, FakeBackend],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base, _, _ = agent
    refused = _write(tmp_path, {"namespace": "boutique", "fault": {}})
    assert cli.main([*base, "submit", "--spec", str(refused)]) == 1
    assert "agent answered 400" in capsys.readouterr().err

    assert cli.main([*base, "submit", "--spec", str(tmp_path / "missing.json")]) == 1
    assert "could not load spec" in capsys.readouterr().err

    not_object = tmp_path / "list.json"
    not_object.write_text("[1, 2]")
    assert cli.main([*base, "submit", "--spec", str(not_object)]) == 1
    assert "must be a JSON/YAML object" in capsys.readouterr().err


def test_a_run_that_errored_exits_one_with_its_reason(
    agent: tuple[list[str], RunQueue, FakeBackend],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base, _, _ = agent
    spec_file = _write(tmp_path, spec("broken", behaviour="raise", fault={}))
    assert cli.main([*base, "submit", "--spec", str(spec_file), "--poll", "0.01"]) == 1
    assert "error: RuntimeError: boom" in capsys.readouterr().out


def test_runs_show_abort_and_info(
    agent: tuple[list[str], RunQueue, FakeBackend],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base, queue, backend = agent
    spec_file = _write(tmp_path, spec("held", behaviour="block", fault={}))
    assert cli.main([*base, "submit", "--spec", str(spec_file), "--no-wait"]) == 0
    run_id = queue.list()[0].id
    assert backend.started.wait(5)
    capsys.readouterr()

    assert cli.main([*base, "runs"]) == 0
    listing = capsys.readouterr().out
    assert run_id in listing and "experiment" in listing and "running" in listing

    assert cli.main([*base, "show", run_id]) == 0
    assert f"run {run_id}: running" in capsys.readouterr().out

    assert cli.main([*base, "abort", run_id]) == 0
    assert "abort requested" in capsys.readouterr().out
    assert finished(queue, run_id).status.value == "aborted"

    assert cli.main([*base, "show", run_id, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "aborted"

    assert cli.main([*base, "info"]) == 0
    assert json.loads(capsys.readouterr().out)["version"] == "test"


def test_the_token_can_come_from_the_environment(
    agent: tuple[list[str], RunQueue, FakeBackend],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base, _, _ = agent
    without_file = base[:3]
    assert cli.main([*without_file, "info"]) == 1
    assert "agent answered 401" in capsys.readouterr().err

    monkeypatch.setenv("CHAOSAGENT_API_TOKEN", TOKEN)
    assert cli.main([*without_file, "info"]) == 0


def test_the_url_can_come_from_the_environment(
    agent: tuple[list[str], RunQueue, FakeBackend], monkeypatch: pytest.MonkeyPatch
) -> None:
    base, _, _ = agent
    monkeypatch.setenv("CHAOSAGENT_AGENT_URL", base[2])
    assert cli.main(["agent", *base[3:], "info"]) == 0


def test_an_unreachable_agent_exits_one(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["agent", "--url", "http://127.0.0.1:9", "runs"]) == 1
    assert "could not reach the agent" in capsys.readouterr().err


def test_every_shipped_example_is_inferred_correctly() -> None:
    examples = Path(__file__).resolve().parents[1] / "examples"
    expected = {
        "experiment-cartservice.json": RunKind.EXPERIMENT,
        "experiment-network-latency.json": RunKind.EXPERIMENT,
        "capacity-cartservice.json": RunKind.CAPACITY,
        "loadtest-frontend.json": RunKind.LOADTEST,
        "loadtest-checkout-spike.yaml": RunKind.LOADTEST,
    }
    for name, kind in expected.items():
        text = (examples / name).read_text()
        document = yaml.safe_load(text) if name.endswith(".yaml") else json.loads(text)
        assert infer_kind(document) is kind, name
    assert infer_kind(experiment_document()) is RunKind.EXPERIMENT
    assert infer_kind(loadtest_document()) is RunKind.LOADTEST
    assert infer_kind(capacity_document()) is RunKind.CAPACITY
    assert infer_kind({"title": "?"}) is None
