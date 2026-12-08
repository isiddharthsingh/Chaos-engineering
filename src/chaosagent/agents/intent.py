"""From a sentence to a typed spec — where the sync CLI meets the async planner.

Every ``--intent`` flag and the ``plan`` commands go through here: one
``asyncio.run()`` around the planner, the "install the agent extra" hint when
the SDK is missing, and planner failures turned into a readable reason. Nothing
in this module changes a cluster; what comes out is a spec that still has to
pass the policy engine and the server-side dry-run like any hand-written one.

Functions return the spec, or a string that says why there is none.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel

from chaosagent.agents.planner import DEFAULT_PLANNER_MODEL, PlannerError
from chaosagent.capacity.spec import CapacitySpec
from chaosagent.config import load_policy_config
from chaosagent.domain.policy import PolicyConfig
from chaosagent.domain.targets import Target
from chaosagent.experiment.spec import ExperimentSpec
from chaosagent.loadtest.spec import LoadTestSpec
from chaosagent.registry import TargetNotFoundError, TargetRegistry

#: The kinds of test the planner can design, as the CLI spells them.
PLAN_KINDS = ("experiment", "loadtest", "capacity")

MODEL_ENV = "CHAOSAGENT_MODEL"

SDK_HINT = (
    "--intent needs the LLM planner; install the agent extra first: "
    "uv sync --extra agent  (or: pip install 'chaosagent[agent]')"
)

PlannedSpec = ExperimentSpec | LoadTestSpec | CapacitySpec

_T = TypeVar("_T")
_SpecT = TypeVar("_SpecT", bound=BaseModel)


@dataclass(frozen=True)
class PlanFailure:
    """Why there is no spec, and the exit code the command should return."""

    exit_code: int
    reason: str


class ExperimentPlanner(Protocol):
    async def plan(self, intent: str, *, target: Target, namespace: str) -> ExperimentSpec: ...


class LoadTestPlanner(Protocol):
    async def plan_loadtest(
        self, intent: str, *, target: Target, namespace: str
    ) -> LoadTestSpec: ...


class CapacityPlanner(Protocol):
    async def plan_capacity(
        self, intent: str, *, target: Target, namespace: str
    ) -> CapacitySpec: ...


class Planner(ExperimentPlanner, LoadTestPlanner, CapacityPlanner, Protocol):
    """Everything :class:`~chaosagent.agents.planner.PlannerHarness` can design."""


def resolve_model(flag: str | None = None) -> str:
    """``--model``, else ``CHAOSAGENT_MODEL``, else the shipped default."""
    return flag or os.environ.get(MODEL_ENV) or DEFAULT_PLANNER_MODEL


def _harness(model: str | None, policy: Path | PolicyConfig | None) -> Planner | str:
    """The real planner, or the reason it cannot be built here. ``policy`` is
    the caps the run will be judged by — a policy file, or the caps themselves
    when they come from an installed agent — so the planner is told the same
    bounds the engine enforces."""
    try:
        import claude_agent_sdk  # noqa: F401
    except ImportError:
        return SDK_HINT
    from chaosagent.agents.planner import PlannerHarness

    caps = policy if isinstance(policy, PolicyConfig) else load_policy_config(policy)
    return PlannerHarness(model=resolve_model(model), policy=caps)


def _await(planning: Coroutine[Any, Any, _T]) -> _T | str:
    """Run one planning coroutine to completion on a fresh event loop."""
    try:
        return asyncio.run(planning)
    except PlannerError as exc:
        return f"planner failed: {exc}"
    except Exception as exc:
        # The SDK drives a Claude Code subprocess: a missing CLI, a missing
        # login or a dropped connection all surface as its own error types.
        # Those are the caller's to fix, not a traceback; anything else is a bug.
        if type(exc).__module__.split(".")[0] != "claude_agent_sdk":
            raise
        return f"planner failed: {type(exc).__name__}: {exc}"


def plan_experiment(
    intent: str,
    *,
    target: Target,
    namespace: str,
    model: str | None = None,
    policy: Path | PolicyConfig | None = None,
    planner: ExperimentPlanner | None = None,
) -> ExperimentSpec | str:
    """Design one chaos experiment from ``intent``."""
    chosen: ExperimentPlanner | str = planner if planner is not None else _harness(model, policy)
    if isinstance(chosen, str):
        return chosen
    return _await(chosen.plan(intent, target=target, namespace=namespace))


def plan_loadtest(
    intent: str,
    *,
    target: Target,
    namespace: str,
    model: str | None = None,
    policy: Path | PolicyConfig | None = None,
    planner: LoadTestPlanner | None = None,
) -> LoadTestSpec | str:
    """Design one load test from ``intent``."""
    chosen: LoadTestPlanner | str = planner if planner is not None else _harness(model, policy)
    if isinstance(chosen, str):
        return chosen
    return _await(chosen.plan_loadtest(intent, target=target, namespace=namespace))


def plan_capacity(
    intent: str,
    *,
    target: Target,
    namespace: str,
    model: str | None = None,
    policy: Path | PolicyConfig | None = None,
    planner: CapacityPlanner | None = None,
) -> CapacitySpec | str:
    """Design one bounded replica change from ``intent``."""
    chosen: CapacityPlanner | str = planner if planner is not None else _harness(model, policy)
    if isinstance(chosen, str):
        return chosen
    return _await(chosen.plan_capacity(intent, target=target, namespace=namespace))


#: The planning function for each of :data:`PLAN_KINDS`.
PLANNERS: dict[str, Callable[..., PlannedSpec | str]] = {
    "experiment": plan_experiment,
    "loadtest": plan_loadtest,
    "capacity": plan_capacity,
}


def plan_for_target(
    plan: Callable[..., _SpecT | str],
    intent: str,
    *,
    registry: TargetRegistry,
    target_id: str,
    namespace: str | None,
    model: str | None = None,
    policy: Path | PolicyConfig | None = None,
    planner: object | None = None,
) -> _SpecT | PlanFailure:
    """What every ``--intent`` flag does: check the request can be scoped, then
    plan with ``plan`` (``plan_experiment``, ``plan_loadtest`` or
    ``plan_capacity``)."""
    if namespace is None:
        return PlanFailure(
            1, "--intent requires --namespace (the planner is confined to one namespace)"
        )
    try:
        target = registry.get(target_id)
    except TargetNotFoundError:
        return PlanFailure(2, f"target {target_id!r} is not registered; cannot verify scope")
    planned = plan(
        intent, target=target, namespace=namespace, model=model, policy=policy, planner=planner
    )
    if isinstance(planned, str):
        return PlanFailure(1, planned)
    return planned
