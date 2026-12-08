"""`chaosagent scale --intent`: the planner writes the replica change."""

from __future__ import annotations

from pathlib import Path

import pytest

from capacity_rig import SPEC, scale_deps, spec_file
from chaosagent.capacity import CapacitySpec
from chaosagent.capacity.runner import CapacitySettings, run_scale
from chaosagent.domain.targets import Target


class FakeCapacityPlanner:
    def __init__(self, spec: CapacitySpec) -> None:
        self.spec = spec
        self.calls: list[tuple[str, str, str]] = []

    async def plan_capacity(self, intent: str, *, target: Target, namespace: str) -> CapacitySpec:
        self.calls.append((intent, target.id, namespace))
        return self.spec


def test_scale_intent_plans_the_change_shows_it_and_applies_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    deps, api = scale_deps([100.0])
    deps.planner = FakeCapacityPlanner(CapacitySpec.model_validate(SPEC))
    settings = CapacitySettings(
        target_id="kind-local", intent="run cartservice one replica leaner", namespace="boutique"
    )

    assert run_scale(settings, deps) == 0

    assert deps.planner.calls == [("run cartservice one replica leaner", "kind-local", "boutique")]
    out = capsys.readouterr().out
    assert out.index("planned change:") < out.index("capacity   :")
    assert '"desired_replicas": 3' in out
    assert api.current == 3


def test_scale_intent_requires_a_namespace(capsys: pytest.CaptureFixture[str]) -> None:
    deps, api = scale_deps([100.0])
    deps.planner = FakeCapacityPlanner(CapacitySpec.model_validate(SPEC))
    assert run_scale(CapacitySettings(target_id="kind-local", intent="one fewer"), deps) == 1
    assert "--namespace" in capsys.readouterr().err
    assert deps.planner.calls == [] and api.current == 4


def test_a_planned_change_over_the_cap_is_still_denied(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The planner is told the caps, but nothing relies on it obeying them.
    deps, api = scale_deps([100.0], current=10)
    deps.planner = FakeCapacityPlanner(CapacitySpec.model_validate(SPEC))  # 10 -> 3
    settings = CapacitySettings(target_id="kind-local", intent="much leaner", namespace="boutique")
    assert run_scale(settings, deps) == 2
    assert "replica-cap" in capsys.readouterr().out
    assert api.current == 10


def test_scale_namespace_alongside_a_spec_must_agree_with_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    deps, _ = scale_deps([100.0])
    settings = CapacitySettings(
        target_id="kind-local", spec_file=spec_file(tmp_path), namespace="payments"
    )
    assert run_scale(settings, deps) == 1
    assert "conflicts with the spec's namespace 'boutique'" in capsys.readouterr().err


def test_cli_scale_passes_the_intent_through(monkeypatch: pytest.MonkeyPatch) -> None:
    import chaosagent.cli as cli

    captured: list[CapacitySettings] = []
    monkeypatch.setattr(cli, "run_scale", lambda settings: captured.append(settings) or 0)
    code = cli.main(
        ["scale", "--target", "kind-local", "--intent", "one fewer", "--namespace", "boutique"]
    )
    assert code == 0
    (settings,) = captured
    assert settings.spec_file is None
    assert (settings.intent, settings.namespace, settings.model) == ("one fewer", "boutique", None)
    with pytest.raises(SystemExit):  # a spec or an intent, never neither
        cli.main(["scale", "--target", "kind-local"])
