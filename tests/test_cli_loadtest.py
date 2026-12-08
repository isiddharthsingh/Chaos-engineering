"""The `chaosagent loadtest` path: exit codes, spec loading and CLI wiring."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from chaosagent import cli
from chaosagent.domain.targets import Target
from chaosagent.loadtest import (
    LoadTestReport,
    LoadTestSpec,
    StopReason,
    compose_scenario_configmap,
)
from chaosagent.loadtest.runner import (
    LoadTestRunnerDeps,
    LoadTestSettings,
    load_spec,
    run_loadtest,
)
from fakes import FakeLoadExecutor
from loadtest_rig import LoadMetrics, load_rig
from loadtest_rig import load_spec as rig_spec

_EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def _spec_file(tmp_path: Path, **overrides: object) -> Path:
    path = tmp_path / "loadtest.json"
    path.write_text(rig_spec(**overrides).model_dump_json())
    return path


def _run(
    tmp_path: Path, *, dry_run: bool = False, spec: dict[str, object] | None = None, **rig: object
) -> tuple[int, Path]:
    deps, _, _, _ = load_rig(**rig)  # type: ignore[arg-type]
    output = tmp_path / "report.json"
    settings = LoadTestSettings(
        target_id="kind-local",
        spec_file=_spec_file(tmp_path, **(spec or {})),
        dry_run=dry_run,
        output=output,
    )
    return run_loadtest(settings, LoadTestRunnerDeps(lifecycle=deps)), output


def test_a_clean_run_exits_0_and_writes_the_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, output = _run(tmp_path, metrics=LoadMetrics(p95_seconds={0: [0.1]}))

    assert code == 0
    report = LoadTestReport.model_validate_json(output.read_text())
    assert report.stop_reason is StopReason.COMPLETED
    assert report.max_sustained_users == 20
    out = capsys.readouterr().out
    assert "answer     : It held 20 users on 1 replica" in out
    assert f"report written to {output}" in out


@pytest.mark.parametrize(
    ("p95", "code"), [({0: [0.1]}, 1), ({0: [0.1], 1: [0.9]}, 3)], ids=["clean", "breach"]
)
def test_an_unwritable_output_path_keeps_the_report_and_the_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], p95: dict[int, list[float]], code: int
) -> None:
    # The test already ran: no traceback, the report is on stdout, a breach is
    # still exit 3 — and a clean run whose report file was lost is an error.
    deps, _, _, _ = load_rig(metrics=LoadMetrics(p95_seconds=p95))
    output = tmp_path / "no-such-dir" / "report.json"
    settings = LoadTestSettings(
        target_id="kind-local", spec_file=_spec_file(tmp_path), output=output
    )

    assert run_loadtest(settings, LoadTestRunnerDeps(lifecycle=deps)) == code

    captured = capsys.readouterr()
    assert "answer     : It held" in captured.out
    assert f"error: could not write {output}" in captured.err


def test_a_breach_exits_3_with_the_breaking_point(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, output = _run(tmp_path, metrics=LoadMetrics(p95_seconds={0: [0.1], 1: [0.9]}))

    assert code == 3
    assert json.loads(output.read_text())["breaking_point_users"] == 15
    assert "STOPPED ON SLO BREACH" in capsys.readouterr().out


def test_stopping_at_autoscale_is_exit_0(tmp_path: Path) -> None:
    code, output = _run(
        tmp_path, spec={"stop_on_autoscale": True}, replicas=[1, 1, 1, 2]
    )
    assert code == 0
    assert json.loads(output.read_text())["stop_reason"] == "autoscaled"


def test_a_policy_denial_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _ = _run(tmp_path, chaos_enabled=False)
    assert code == 2
    assert "policy pre-flight denied" in capsys.readouterr().out


def test_an_unregistered_target_exits_2(tmp_path: Path) -> None:
    code, _ = _run(tmp_path, registered=False)
    assert code == 2


def test_an_admission_denial_exits_2(tmp_path: Path) -> None:
    code, _ = _run(tmp_path, executor=FakeLoadExecutor(deny_dry_run="[load-cap] too many pods"))
    assert code == 2


def test_a_missing_scenario_script_is_operational_exit_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Fixing the install is the remedy, so automation must not read this as a
    # policy verdict.
    code, _ = _run(tmp_path, installed=None)
    assert code == 1
    assert "chaosagent loadtest-script --namespace boutique" in capsys.readouterr().out


def test_a_generator_that_never_starts_exits_1(tmp_path: Path) -> None:
    code, _ = _run(tmp_path, executor=FakeLoadExecutor(stages=["", "error"]))
    assert code == 1


def test_dry_run_exits_0_without_generating_load(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    executor = FakeLoadExecutor()
    code, output = _run(tmp_path, dry_run=True, executor=executor)

    assert code == 0
    assert not executor.applied
    assert "pre-flight passed" in capsys.readouterr().out
    # No load was generated, so no scored report is written.
    assert not output.exists()


def test_a_denied_dry_run_still_exits_2(tmp_path: Path) -> None:
    code, _ = _run(tmp_path, dry_run=True, concurrent=1)
    assert code == 2


def test_spec_target_mismatch_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    deps, executor, _, _ = load_rig()
    settings = LoadTestSettings(target_id="eks-staging", spec_file=_spec_file(tmp_path))
    assert run_loadtest(settings, LoadTestRunnerDeps(lifecycle=deps)) == 1
    assert "spec targets 'kind-local' but --target is 'eks-staging'" in capsys.readouterr().err
    assert not executor.dry_runs


def test_a_missing_spec_file_exits_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    deps, _, _, _ = load_rig()
    settings = LoadTestSettings(target_id="kind-local", spec_file=tmp_path / "absent.json")
    assert run_loadtest(settings, LoadTestRunnerDeps(lifecycle=deps)) == 1
    assert "could not load spec" in capsys.readouterr().err


def test_an_invalid_spec_exits_1_and_names_the_problem(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "bad.json"
    document = json.loads(rig_spec().model_dump_json())
    document["journey"]["requests"][0]["url"] = "http://example.com/"
    path.write_text(json.dumps(document))
    deps, _, _, _ = load_rig()

    code = run_loadtest(
        LoadTestSettings(target_id="kind-local", spec_file=path),
        LoadTestRunnerDeps(lifecycle=deps),
    )

    assert code == 1
    assert "must address a Service in namespace 'boutique'" in capsys.readouterr().err


def test_yaml_specs_load_like_json_ones(tmp_path: Path) -> None:
    document = json.loads(rig_spec().model_dump_json())
    path = tmp_path / "loadtest.yaml"
    path.write_text(yaml.safe_dump(document))
    assert load_spec(path) == rig_spec()


def test_malformed_yaml_is_reported_not_raised(tmp_path: Path) -> None:
    path = tmp_path / "broken.yml"
    path.write_text("title: [unclosed")
    result = load_spec(path)
    assert isinstance(result, str) and "could not load spec" in result


@pytest.mark.parametrize("name", ["loadtest-frontend.json", "loadtest-checkout-spike.yaml"])
def test_example_specs_are_valid(name: str) -> None:
    spec = load_spec(_EXAMPLES / name)
    assert not isinstance(spec, str), spec
    assert spec.target_id == "kind-local" and spec.namespace == "boutique"


def test_cli_loadtest_subcommand_builds_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: list[LoadTestSettings] = []

    def fake_run(settings: LoadTestSettings) -> int:
        captured.append(settings)
        return 0

    monkeypatch.setattr(cli, "run_loadtest", fake_run)
    store = tmp_path / "targets.json"
    code = cli.main(
        [
            "--store",
            str(store),
            "loadtest",
            "--target",
            "kind-local",
            "--spec",
            "spec.json",
            "--prom-url",
            "http://prom:9090",
            "--k6-remote-write-url",
            "http://prom.monitoring.svc:9090/api/v1/write",
            "--k6-image",
            "mirror/k6:2.4.0",
            "--context",
            "kind-chaosagent",
            "--dry-run",
            "--output",
            "report.json",
        ]
    )

    assert code == 0
    (settings,) = captured
    assert settings.target_id == "kind-local"
    assert settings.store == store
    assert settings.spec_file == Path("spec.json")
    assert settings.prometheus_url == "http://prom:9090"
    assert settings.k6_remote_write_url == "http://prom.monitoring.svc:9090/api/v1/write"
    assert settings.k6_image == "mirror/k6:2.4.0"
    assert settings.context == "kind-chaosagent"
    assert settings.dry_run is True
    assert settings.output == Path("report.json")


def test_cli_loadtest_requires_a_spec_or_an_intent() -> None:
    with pytest.raises(SystemExit):
        cli.main(["loadtest", "--target", "kind-local"])
    with pytest.raises(SystemExit):  # one or the other, never both
        cli.main(["loadtest", "--target", "kind-local", "--spec", "s.json", "--intent", "x"])


def test_cli_loadtest_passes_the_intent_through(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[LoadTestSettings] = []
    monkeypatch.setattr(cli, "run_loadtest", lambda settings: captured.append(settings) or 0)
    code = cli.main(
        [
            "loadtest",
            "--target",
            "kind-local",
            "--intent",
            "how many users before the frontend scales",
            "--namespace",
            "boutique",
            "--model",
            "some-model",
        ]
    )
    assert code == 0
    (settings,) = captured
    assert settings.spec_file is None
    assert settings.intent == "how many users before the frontend scales"
    assert settings.namespace == "boutique"
    assert settings.model == "some-model"


# -- --intent: the planner writes the spec ---------------------------------------------


class FakeLoadPlanner:
    def __init__(self, spec: LoadTestSpec) -> None:
        self.spec = spec
        self.calls: list[tuple[str, str, str]] = []

    async def plan_loadtest(self, intent: str, *, target: Target, namespace: str) -> LoadTestSpec:
        self.calls.append((intent, target.id, namespace))
        return self.spec


def test_intent_plans_the_load_test_shows_it_and_runs_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    deps, executor, _, _ = load_rig(metrics=LoadMetrics(p95_seconds={0: [0.1]}))
    planner = FakeLoadPlanner(rig_spec())
    settings = LoadTestSettings(
        target_id="kind-local", intent="how many users can it hold", namespace="boutique"
    )

    assert run_loadtest(settings, LoadTestRunnerDeps(lifecycle=deps, planner=planner)) == 0

    assert planner.calls == [("how many users can it hold", "kind-local", "boutique")]
    out = capsys.readouterr().out
    # The model's plan is printed before the answer it led to.
    assert out.index("planned load test:") < out.index("answer     : It held 20 users")
    assert '"url": "http://frontend/"' in out
    assert executor.deleted  # it really ran, and cleaned up


def test_intent_requires_a_namespace(capsys: pytest.CaptureFixture[str]) -> None:
    deps, executor, _, _ = load_rig()
    planner = FakeLoadPlanner(rig_spec())
    settings = LoadTestSettings(target_id="kind-local", intent="ramp it")
    assert run_loadtest(settings, LoadTestRunnerDeps(lifecycle=deps, planner=planner)) == 1
    assert "--namespace" in capsys.readouterr().err
    assert planner.calls == [] and executor.applied == []


def test_intent_for_an_unregistered_target_exits_2() -> None:
    deps, _, _, _ = load_rig(registered=False)
    planner = FakeLoadPlanner(rig_spec())
    settings = LoadTestSettings(target_id="kind-local", intent="ramp it", namespace="boutique")
    assert run_loadtest(settings, LoadTestRunnerDeps(lifecycle=deps, planner=planner)) == 2
    assert planner.calls == []


def test_a_planned_load_test_still_goes_through_the_policy_engine(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The planner is told the caps, but nothing relies on it obeying them.
    deps, executor, _, _ = load_rig(chaos_enabled=False)
    settings = LoadTestSettings(target_id="kind-local", intent="ramp it", namespace="boutique")
    planner = FakeLoadPlanner(rig_spec())
    assert run_loadtest(settings, LoadTestRunnerDeps(lifecycle=deps, planner=planner)) == 2
    assert "policy pre-flight denied" in capsys.readouterr().out
    assert executor.applied == []


def test_namespace_alongside_a_spec_must_agree_with_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    deps, _, _, _ = load_rig()
    settings = LoadTestSettings(
        target_id="kind-local", spec_file=_spec_file(tmp_path), namespace="payments"
    )
    assert run_loadtest(settings, LoadTestRunnerDeps(lifecycle=deps)) == 1
    assert "conflicts with the spec's namespace 'boutique'" in capsys.readouterr().err


def test_neither_a_spec_nor_an_intent_exits_1(capsys: pytest.CaptureFixture[str]) -> None:
    deps, _, _, _ = load_rig()
    code = run_loadtest(LoadTestSettings(target_id="kind-local"), LoadTestRunnerDeps(deps))
    assert code == 1
    assert "requires --spec or --intent" in capsys.readouterr().err


def test_cli_loadtest_script_prints_an_applyable_configmap(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["loadtest-script", "--namespace", "payments"]) == 0
    out = capsys.readouterr().out
    assert yaml.safe_load(out) == compose_scenario_configmap("payments")
    # The script is a readable literal block, not one escaped line.
    assert "scenario.js: |" in out


def test_cli_loadtest_script_refuses_a_bad_namespace(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["loadtest-script", "--namespace", "Not_A_Namespace"]) == 1
    assert "must be a DNS label" in capsys.readouterr().err
