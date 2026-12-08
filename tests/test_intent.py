"""From a sentence to a spec: the seam between the sync CLI and the planner."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from chaosagent.agents import intent
from chaosagent.agents.intent import (
    MODEL_ENV,
    PLAN_KINDS,
    PLANNERS,
    SDK_HINT,
    PlanFailure,
    plan_capacity,
    plan_experiment,
    plan_for_target,
    plan_loadtest,
    resolve_model,
)
from chaosagent.agents.planner import DEFAULT_PLANNER_MODEL, PlannerError
from chaosagent.capacity.spec import CapacitySpec
from chaosagent.domain.targets import Target
from chaosagent.experiment.spec import ExperimentSpec
from chaosagent.loadtest.spec import LoadTestSpec
from chaosagent.registry import TargetRegistry
from loadtest_rig import load_spec
from server_rig import AGENT_TARGET, capacity_document, experiment_document

_LOADTEST = load_spec()
_CAPACITY = CapacitySpec.model_validate({**capacity_document(), "target_id": "kind-local"})
_EXPERIMENT = ExperimentSpec.model_validate({**experiment_document(), "target_id": "kind-local"})


class FakePlanner:
    """Answers each kind with a canned spec, or raises what it was given."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[tuple[str, str, str, str]] = []

    def _answer(self, kind: str, intent: str, target: Target, namespace: str) -> None:
        self.calls.append((kind, intent, target.id, namespace))
        if self.error is not None:
            raise self.error

    async def plan(self, intent: str, *, target: Target, namespace: str) -> ExperimentSpec:
        self._answer("experiment", intent, target, namespace)
        return _EXPERIMENT

    async def plan_loadtest(self, intent: str, *, target: Target, namespace: str) -> LoadTestSpec:
        self._answer("loadtest", intent, target, namespace)
        return _LOADTEST

    async def plan_capacity(self, intent: str, *, target: Target, namespace: str) -> CapacitySpec:
        self._answer("capacity", intent, target, namespace)
        return _CAPACITY


def _registry() -> TargetRegistry:
    registry = TargetRegistry()
    registry.register(AGENT_TARGET)
    return registry


def test_every_kind_has_a_planning_function() -> None:
    assert set(PLANNERS) == set(PLAN_KINDS) == {"experiment", "loadtest", "capacity"}


def test_each_function_asks_the_planner_for_its_own_kind() -> None:
    planner = FakePlanner()
    scope = {"target": AGENT_TARGET, "namespace": "boutique", "planner": planner}
    assert plan_experiment("kill a pod", **scope) is _EXPERIMENT  # type: ignore[arg-type]
    assert plan_loadtest("ramp it", **scope) is _LOADTEST  # type: ignore[arg-type]
    assert plan_capacity("one fewer", **scope) is _CAPACITY  # type: ignore[arg-type]
    assert [call[0] for call in planner.calls] == ["experiment", "loadtest", "capacity"]
    assert planner.calls[1] == ("loadtest", "ramp it", "kind-local", "boutique")


def test_the_model_comes_from_the_flag_then_the_environment_then_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(MODEL_ENV, raising=False)
    assert resolve_model() == DEFAULT_PLANNER_MODEL
    monkeypatch.setenv(MODEL_ENV, "model-from-env")
    assert resolve_model() == "model-from-env"
    assert resolve_model("model-from-flag") == "model-from-flag"


def test_planning_needs_a_namespace_to_be_confined_to() -> None:
    planner = FakePlanner()
    failure = plan_for_target(
        plan_loadtest,
        "ramp it",
        registry=_registry(),
        target_id="kind-local",
        namespace=None,
        planner=planner,
    )
    assert isinstance(failure, PlanFailure)
    assert failure.exit_code == 1 and "--namespace" in failure.reason
    assert planner.calls == []


def test_an_unregistered_target_is_refused_before_the_planner_runs() -> None:
    planner = FakePlanner()
    failure = plan_for_target(
        plan_loadtest,
        "ramp it",
        registry=TargetRegistry(),
        target_id="kind-local",
        namespace="boutique",
        planner=planner,
    )
    assert failure == PlanFailure(2, "target 'kind-local' is not registered; cannot verify scope")
    assert planner.calls == []


def test_a_planned_spec_is_returned_as_its_own_type() -> None:
    planned = plan_for_target(
        plan_capacity,
        "one fewer",
        registry=_registry(),
        target_id="kind-local",
        namespace="boutique",
        planner=FakePlanner(),
    )
    assert planned is _CAPACITY


def test_a_plan_the_model_could_not_get_right_is_a_reason_not_a_traceback() -> None:
    failure = plan_for_target(
        plan_loadtest,
        "ramp it",
        registry=_registry(),
        target_id="kind-local",
        namespace="boutique",
        planner=FakePlanner(PlannerError("the final fenced block is not a valid LoadTestSpec")),
    )
    assert isinstance(failure, PlanFailure) and failure.exit_code == 1
    assert failure.reason.startswith("planner failed: the final fenced block")


def test_without_the_sdk_the_reason_is_how_to_install_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", None)
    reason = plan_loadtest("ramp it", target=AGENT_TARGET, namespace="boutique")
    assert reason == SDK_HINT and "--extra agent" in reason


def test_an_sdk_failure_is_reported_and_anything_else_is_raised() -> None:
    # A missing Claude Code CLI or login is the caller's to fix; a bug is not.
    sdk_error = type("CLINotFoundError", (Exception,), {"__module__": "claude_agent_sdk._errors"})
    reason = plan_loadtest(
        "ramp it",
        target=AGENT_TARGET,
        namespace="boutique",
        planner=FakePlanner(sdk_error("Claude Code not found")),
    )
    assert reason == "planner failed: CLINotFoundError: Claude Code not found"
    with pytest.raises(RuntimeError, match="a bug"):
        plan_loadtest(
            "ramp it",
            target=AGENT_TARGET,
            namespace="boutique",
            planner=FakePlanner(RuntimeError("a bug")),
        )


def test_the_planner_is_told_the_caps_of_the_policy_the_run_is_judged_by(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("claude_agent_sdk")
    policy = tmp_path / "engine.yaml"
    policy.write_text("max_load_users: 123\n")
    monkeypatch.setenv(MODEL_ENV, "model-from-env")

    harness = intent._harness(None, policy)

    assert not isinstance(harness, str)
    assert harness.policy.max_load_users == 123  # type: ignore[attr-defined]
    assert harness.model == "model-from-env"  # type: ignore[attr-defined]


def test_plan_for_target_hands_the_policy_to_the_planning_function() -> None:
    seen: dict[str, object] = {}

    def plan(intent: str, **scope: object) -> LoadTestSpec:
        seen.update(scope)
        return _LOADTEST

    plan_for_target(
        plan,
        "ramp it",
        registry=_registry(),
        target_id="kind-local",
        namespace="boutique",
        model="some-model",
        policy=Path("custom.yaml"),
    )
    assert seen["policy"] == Path("custom.yaml") and seen["model"] == "some-model"
