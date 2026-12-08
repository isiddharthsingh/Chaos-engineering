"""CLI smoke tests exercising register/list/check end to end."""

from __future__ import annotations

import json
import os
import signal
from pathlib import Path

import pytest

from chaosagent import cli
from chaosagent.cli import main
from chaosagent.loadtest import LoadTestSpec
from loadtest_rig import load_spec

TARGET = {
    "id": "kind-local",
    "name": "Local kind cluster",
    "kind": "kubernetes",
    "environment": "dev",
    "provider": "kind",
    "allowed_namespaces": ["payments"],
    "credential": {"service_account": "agent-experimenter"},
}

PROD_TARGET = {
    "id": "prod-cluster",
    "name": "Prod",
    "kind": "kubernetes",
    "environment": "prod",
    "provider": "eks",
    "allowed_namespaces": ["payments"],
    "credential": {"service_account": "agent-observer"},
}


def _write(path: Path, payload: dict[str, object]) -> Path:
    path.write_text(json.dumps(payload))
    return path


def _register(store: Path, tmp_path: Path, target: dict[str, object]) -> None:
    target_file = _write(tmp_path / f"{target['id']}.json", target)
    assert main(["--store", str(store), "register", str(target_file)]) == 0


def test_register_then_list(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = tmp_path / "targets.json"
    _register(store, tmp_path, TARGET)
    assert main(["--store", str(store), "list"]) == 0
    out = capsys.readouterr().out
    assert "kind-local" in out and "chaos-capable" in out


def test_check_unregistered_target_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = tmp_path / "targets.json"
    action = {
        "action_type": "inject_fault",
        "target_id": "ghost",
        "environment": "dev",
        "namespace": "payments",
        "namespace_chaos_enabled": True,
        "fault": {"fault_type": "pod_kill", "ratio": 0.3, "duration_seconds": 60},
        "ttl_seconds": 300,
    }
    action_file = _write(tmp_path / "a.json", action)
    assert main(["--store", str(store), "check", str(action_file)]) == 2
    assert "not registered" in capsys.readouterr().out


def test_check_denies_unlabelled_namespace(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = tmp_path / "targets.json"
    _register(store, tmp_path, TARGET)
    action = {
        "action_type": "inject_fault",
        "target_id": "kind-local",
        "environment": "dev",
        "namespace": "payments",
        "namespace_chaos_enabled": False,
        "fault": {"fault_type": "pod_kill", "ratio": 0.3, "duration_seconds": 60},
        "ttl_seconds": 300,
    }
    action_file = _write(tmp_path / "a.json", action)
    assert main(["--store", str(store), "check", str(action_file)]) == 2
    assert "require-chaos-namespace" in capsys.readouterr().out


def test_check_denies_spoofed_prod_environment(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The action LIES about being dev; the registered target is prod. Resolution
    # from the registry must win and env-scope must deny.
    store = tmp_path / "targets.json"
    _register(store, tmp_path, PROD_TARGET)
    action = {
        "action_type": "inject_fault",
        "target_id": "prod-cluster",
        "environment": "dev",  # spoofed
        "namespace": "payments",
        "namespace_chaos_enabled": True,
        "fault": {"fault_type": "pod_kill", "ratio": 0.3, "duration_seconds": 60},
        "ttl_seconds": 300,
    }
    action_file = _write(tmp_path / "a.json", action)
    assert main(["--store", str(store), "check", str(action_file)]) == 2
    assert "env-scope" in capsys.readouterr().out


def test_check_denies_out_of_scope_namespace(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = tmp_path / "targets.json"
    _register(store, tmp_path, TARGET)  # scope is ["payments"]
    action = {
        "action_type": "inject_fault",
        "target_id": "kind-local",
        "environment": "dev",
        "namespace": "boutique",  # not in the target's allowed_namespaces
        "namespace_chaos_enabled": True,
        "fault": {"fault_type": "pod_kill", "ratio": 0.3, "duration_seconds": 60},
        "ttl_seconds": 300,
    }
    action_file = _write(tmp_path / "a.json", action)
    assert main(["--store", str(store), "check", str(action_file)]) == 2
    assert "namespace-scope" in capsys.readouterr().out


def test_check_allows_valid_action(tmp_path: Path) -> None:
    store = tmp_path / "targets.json"
    _register(store, tmp_path, TARGET)
    action = {
        "action_type": "inject_fault",
        "target_id": "kind-local",
        "environment": "dev",
        "namespace": "payments",
        "namespace_chaos_enabled": True,
        "fault": {"fault_type": "pod_kill", "ratio": 0.3, "duration_seconds": 60},
        "ttl_seconds": 300,
    }
    action_file = _write(tmp_path / "a.json", action)
    assert main(["--store", str(store), "check", str(action_file)]) == 0


# -- sweep: crash recovery from the CLI ----------------------------------------------


class _SweepExecutor:
    """Stands in for ChaosMeshExecutor: records what was swept."""

    swept: list[str] = []
    fail_on: str | None = None

    def __init__(self, api: object, gate: object) -> None:
        self.api = api

    def sweep(self, namespace: str) -> list[str]:
        if namespace == type(self).fail_on:
            raise RuntimeError("api unreachable")
        type(self).swept.append(namespace)
        return [f"PodChaos/left-in-{namespace}"] if namespace == "boutique" else []


@pytest.fixture
def sweeping(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    _SweepExecutor.swept = []
    _SweepExecutor.fail_on = None
    monkeypatch.setattr(cli, "ChaosMeshExecutor", _SweepExecutor)
    monkeypatch.setattr(cli, "build_experimenter_api", lambda **kwargs: object())
    store = tmp_path / "targets.json"
    _register(store, tmp_path, {**TARGET, "allowed_namespaces": ["boutique", "shop"]})
    return store


def test_sweep_removes_leftovers_in_every_allowed_namespace(
    sweeping: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--store", str(sweeping), "sweep", "--target", "kind-local"]) == 0
    out = capsys.readouterr().out
    assert "removed PodChaos/left-in-boutique in boutique" in out
    assert "nothing to remove in shop" in out
    assert _SweepExecutor.swept == ["boutique", "shop"]


def test_sweep_can_be_narrowed_but_never_widened(
    sweeping: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = ["--store", str(sweeping), "sweep", "--target", "kind-local"]
    assert main([*base, "--namespace", "shop"]) == 0
    assert _SweepExecutor.swept == ["shop"]

    assert main([*base, "--namespace", "kube-system"]) == 2
    assert "kube-system is outside the namespaces" in capsys.readouterr().err
    assert _SweepExecutor.swept == ["shop"]


def test_sweep_reports_a_namespace_it_could_not_reach_and_carries_on(
    sweeping: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _SweepExecutor.fail_on = "boutique"
    assert main(["--store", str(sweeping), "sweep", "--target", "kind-local"]) == 1
    assert "could not sweep boutique: api unreachable" in capsys.readouterr().err
    assert _SweepExecutor.swept == ["shop"]


def test_sweep_needs_a_registered_target(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--store", str(tmp_path / "none.json"), "sweep", "--target", "ghost"]) == 1
    assert "target 'ghost' is not registered" in capsys.readouterr().err


# -- SIGTERM unwinds like Ctrl-C ---------------------------------------------------------


def test_sigterm_during_a_command_unwinds_the_stack_and_is_restored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A cancelled CI job sends SIGTERM. It must raise through the lifecycle
    # (whose teardown runs on any BaseException), not kill the process with a
    # fault or load still applied.
    seen: list[object] = []

    def _command(args: object) -> int:
        seen.append(signal.getsignal(signal.SIGTERM))
        os.kill(os.getpid(), signal.SIGTERM)
        return 0  # pragma: no cover — the signal interrupts before this

    monkeypatch.setattr(cli, "_cmd_list", _command)
    before = signal.getsignal(signal.SIGTERM)

    with pytest.raises(SystemExit) as stopped:
        main(["--store", str(tmp_path / "targets.json"), "list"])

    assert stopped.value.code == 128 + signal.SIGTERM
    assert seen == [cli._terminate]
    assert signal.getsignal(signal.SIGTERM) is before


# -- plan: plain English in, a spec out, nothing run ------------------------------------


def _planned_loadtest(calls: list[dict[str, object]]) -> object:
    def plan(intent: str, **scope: object) -> object:
        calls.append({"intent": intent, **scope})
        return load_spec()

    return plan


def test_plan_prints_a_spec_the_run_commands_accept(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "targets.json"
    _register(store, tmp_path, {**TARGET, "allowed_namespaces": ["boutique"]})
    calls: list[dict[str, object]] = []
    monkeypatch.setitem(cli.PLANNERS, "loadtest", _planned_loadtest(calls))
    capsys.readouterr()

    code = main(
        ["--store", str(store), "plan", "--kind", "loadtest", "--target", "kind-local",
         "--namespace", "boutique", "--intent", "how many users before it scales",
         "--model", "some-model"]  # fmt: skip
    )

    assert code == 0
    (call,) = calls
    assert call["intent"] == "how many users before it scales"
    assert call["namespace"] == "boutique" and call["model"] == "some-model"
    assert call["target"].id == "kind-local"  # type: ignore[attr-defined]
    printed = capsys.readouterr().out
    assert LoadTestSpec.model_validate_json(printed) == load_spec()


def test_plan_output_writes_the_spec_and_says_how_to_run_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "targets.json"
    _register(store, tmp_path, {**TARGET, "allowed_namespaces": ["boutique"]})
    monkeypatch.setitem(cli.PLANNERS, "loadtest", _planned_loadtest([]))
    output = tmp_path / "planned.json"

    code = main(
        ["--store", str(store), "plan", "--kind", "loadtest", "--target", "kind-local",
         "--namespace", "boutique", "--intent", "ramp it", "--output", str(output)]  # fmt: skip
    )

    assert code == 0
    assert LoadTestSpec.model_validate_json(output.read_text()) == load_spec()
    assert f"chaosagent loadtest --target kind-local --spec {output}" in capsys.readouterr().out


def test_plan_reports_why_there_is_no_spec(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "targets.json"
    base = ["--store", str(store), "plan", "--kind", "capacity", "--target", "kind-local",
            "--namespace", "boutique", "--intent", "one fewer"]  # fmt: skip
    monkeypatch.setitem(cli.PLANNERS, "capacity", lambda intent, **scope: "planner failed: no")

    assert main(base) == 2  # nothing to scope the plan to
    assert "not registered" in capsys.readouterr().err

    _register(store, tmp_path, TARGET)
    assert main(base) == 1
    assert "error: planner failed: no" in capsys.readouterr().err


def test_plan_requires_a_known_kind() -> None:
    with pytest.raises(SystemExit):
        main(["plan", "--kind", "soak", "--target", "t", "--namespace", "n", "--intent", "x"])


def test_plan_prints_the_spec_when_the_output_path_cannot_be_written(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The plan cost a model call; a typo in --output must not throw it away.
    store = tmp_path / "targets.json"
    _register(store, tmp_path, {**TARGET, "allowed_namespaces": ["boutique"]})
    monkeypatch.setitem(cli.PLANNERS, "loadtest", _planned_loadtest([]))
    capsys.readouterr()
    output = tmp_path / "no-such-dir" / "planned.json"

    code = main(
        ["--store", str(store), "plan", "--kind", "loadtest", "--target", "kind-local",
         "--namespace", "boutique", "--intent", "ramp it", "--output", str(output)]  # fmt: skip
    )

    captured = capsys.readouterr()
    assert code == 1
    assert LoadTestSpec.model_validate_json(captured.out) == load_spec()
    assert f"error: could not write {output}" in captured.err
