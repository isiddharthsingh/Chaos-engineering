"""Planner: prompt contract and spec extraction (SDK-free), harness wiring (gated)."""

from __future__ import annotations

import asyncio
import json

import pytest

from chaosagent.agents.planner import (
    PLANNER_SYSTEM_PROMPT,
    PlannerError,
    PlannerHarness,
    capacity_system_prompt,
    experiment_system_prompt,
    extract_capacity_spec,
    extract_experiment_spec,
    extract_loadtest_spec,
    loadtest_system_prompt,
)
from chaosagent.capacity.spec import CapacitySpec
from chaosagent.config import load_policy_config
from chaosagent.domain.enums import EnvironmentTier, TargetKind
from chaosagent.domain.policy import PolicyConfig
from chaosagent.domain.targets import CredentialRef, Target
from chaosagent.experiment.spec import ExperimentSpec
from chaosagent.loadtest.spec import LoadTestSpec
from loadtest_rig import load_spec

_SPEC = {
    "title": "cartservice survives a one-third pod kill",
    "target_id": "kind-local",
    "namespace": "boutique",
    "fault": {
        "fault_type": "pod_kill",
        "selector": {"app": "cartservice"},
        "ratio": 0.34,
        "duration_seconds": 60,
    },
    "hypotheses": [
        {
            "name": "replicas",
            "query": 'kube_deployment_status_replicas_available{deployment="cartservice"}',
            "comparator": ">=",
            "threshold": 1.0,
        }
    ],
    "ttl_seconds": 300,
}


def _fenced(payload: object, tag: str = "json") -> str:
    return f"```{tag}\n{json.dumps(payload, indent=2)}\n```"


def test_extract_parses_a_fenced_json_block() -> None:
    text = f"Here is the experiment I propose:\n\n{_fenced(_SPEC)}\n\nRationale: ..."
    spec = extract_experiment_spec(text)
    assert spec.target_id == "kind-local"
    assert spec.fault.fault_type.value == "pod_kill"
    assert spec.hypotheses[0].comparator.value == ">="


def test_extract_accepts_untagged_fences() -> None:
    spec = extract_experiment_spec(_fenced(_SPEC, tag=""))
    assert spec.namespace == "boutique"


def test_extract_uses_the_final_block_as_the_answer() -> None:
    draft = dict(_SPEC, title="draft attempt")
    text = f"{_fenced(draft)}\n\nOn reflection, corrected:\n{_fenced(_SPEC)}"
    assert extract_experiment_spec(text).title == _SPEC["title"]


def test_extract_raises_when_the_final_block_is_invalid() -> None:
    # A retracted-but-valid earlier draft must NOT be executed when the model's
    # final block is malformed; raising lets the repair turn fire instead.
    text = f"{_fenced(_SPEC)}\n\nOn reflection:\n```json\n{{\"note\": \"not a spec\"}}\n```"
    with pytest.raises(PlannerError, match="final fenced block"):
        extract_experiment_spec(text)


def test_extract_without_a_block_raises() -> None:
    with pytest.raises(PlannerError, match="fenced"):
        extract_experiment_spec("I could not design an experiment.")


def test_extract_with_only_invalid_specs_raises_with_the_validation_error() -> None:
    bad = dict(_SPEC, ttl_seconds=-1)
    with pytest.raises(PlannerError, match="ttl_seconds"):
        extract_experiment_spec(_fenced(bad))


def test_system_prompt_embeds_schema_and_caps() -> None:
    # The schema, the numeric caps, and the supported fault families all appear
    # so the model plans inside the same bounds the engine enforces.
    assert "ExperimentSpec" in PLANNER_SYSTEM_PROMPT
    assert '"properties"' in PLANNER_SYSTEM_PROMPT
    for cap in ("0.5", "900", "3600"):
        assert cap in PLANNER_SYSTEM_PROMPT
    for family in (
        "pod_kill",
        "network_latency",
        "cpu_stress",
        "io_stress",
        "dns_chaos",
        "time_skew",
    ):
        assert family in PLANNER_SYSTEM_PROMPT
    assert "read-only" in PLANNER_SYSTEM_PROMPT.lower()


# -- SDK-dependent wiring (skipped without the `agent` extra) --------------------


def test_planner_harness_is_read_only() -> None:
    pytest.importorskip("claude_agent_sdk")
    from chaosagent.agents.permission import RunMode

    harness = PlannerHarness()
    assert harness.gate.mode is RunMode.OBSERVE
    options = harness.build_options()
    assert set(options.mcp_servers) == {"kubernetes", "prometheus", "grafana"}
    assert options.can_use_tool is not None
    assert "Bash" in (options.disallowed_tools or [])


# -- load tests and capacity changes ---------------------------------------------------

_LOADTEST = load_spec().model_dump(mode="json")

_CAPACITY = {
    "title": "run cartservice one replica leaner",
    "target_id": "kind-local",
    "namespace": "boutique",
    "workload": {"kind": "deployment", "name": "cartservice"},
    "desired_replicas": 3,
    "hypotheses": [
        {"name": "latency", "query": "latency_p95", "comparator": "<", "threshold": 200.0}
    ],
    "ttl_seconds": 300,
}

_TARGET = Target(
    id="kind-local",
    name="Local kind rig",
    kind=TargetKind.KUBERNETES,
    environment=EnvironmentTier.DEV,
    provider="kind",
    allowed_namespaces=["boutique"],
    credential=CredentialRef(service_account="agent-experimenter"),
)


def test_extract_loadtest_spec_validates_as_a_load_test() -> None:
    spec = extract_loadtest_spec(f"Plan:\n{_fenced(_LOADTEST)}")
    assert spec.workload.name == "frontend"
    assert spec.profile.peak_users == 20


def test_an_experiment_is_not_accepted_as_a_load_test() -> None:
    with pytest.raises(PlannerError, match="not a valid LoadTestSpec"):
        extract_loadtest_spec(_fenced(_SPEC))


def test_extract_capacity_spec_validates_as_a_replica_change() -> None:
    assert extract_capacity_spec(_fenced(_CAPACITY)).desired_replicas == 3
    with pytest.raises(PlannerError, match="not a valid CapacitySpec"):
        extract_capacity_spec(_fenced(dict(_CAPACITY, desired_replicas=0)))


def test_the_loadtest_prompt_quotes_the_caps_the_engine_enforces() -> None:
    caps = PolicyConfig(
        max_load_users=321,
        max_load_duration_seconds=654,
        max_load_parallelism=7,
        max_ttl_seconds=987,
    )
    prompt = loadtest_system_prompt(caps)
    for cap in ("321", "654", "7 (load-generator pods)", "987"):
        assert cap in prompt
    assert "LoadTestSpec" in prompt and '"properties"' in prompt
    assert "READ-ONLY" in prompt
    assert "http://<service>.<namespace>.svc:<port>" in prompt
    # It fills in a spec; it never authors the script the load generator runs.
    assert "never write a load script" in prompt


def test_the_capacity_prompt_quotes_the_replica_cap_both_ways() -> None:
    prompt = capacity_system_prompt(PolicyConfig(max_replica_pct_change=0.25, max_ttl_seconds=1234))
    assert "at most 25%" in prompt and "1234" in prompt
    assert "the way back must fit the same cap" in prompt
    assert "scale-to-zero is refused" in prompt
    assert "CapacitySpec" in prompt and '"properties"' in prompt


class _Scripted(PlannerHarness):
    """The real harness with the model turn replaced by canned replies."""

    def __init__(
        self, replies: list[str], *, policy: PolicyConfig | None = None, **kwargs: object
    ) -> None:
        super().__init__(policy=policy or PolicyConfig(), **kwargs)  # type: ignore[arg-type]
        self.replies = list(replies)
        self.turns: list[tuple[str, str]] = []

    async def _query(self, prompt: str, system_prompt: str = PLANNER_SYSTEM_PROMPT) -> str:
        self.turns.append((prompt, system_prompt))
        return self.replies.pop(0)


def test_plan_loadtest_asks_once_and_returns_the_typed_spec() -> None:
    harness = _Scripted([_fenced(_LOADTEST)])
    spec = asyncio.run(
        harness.plan_loadtest(
            "how many users before the frontend scales", target=_TARGET, namespace="boutique"
        )
    )
    assert isinstance(spec, LoadTestSpec)
    ((prompt, system),) = harness.turns
    assert system == loadtest_system_prompt(PolicyConfig())
    assert "Design one load test." in prompt
    assert "Intent: how many users before the frontend scales" in prompt
    assert "Target id: kind-local (kubernetes, kind, dev)" in prompt
    assert "Namespace: boutique" in prompt


def test_a_plan_for_another_namespace_is_sent_back_for_repair() -> None:
    elsewhere = load_spec(
        namespace="payments", journey={"requests": [{"url": "http://frontend.payments.svc/"}]}
    )
    harness = _Scripted([_fenced(elsewhere.model_dump(mode="json")), _fenced(_LOADTEST)])
    spec = asyncio.run(harness.plan_loadtest("ramp it", target=_TARGET, namespace="boutique"))
    assert spec.namespace == "boutique"
    repair, system = harness.turns[1]
    assert "It was rejected: spec lands in namespace 'payments'" in repair
    assert system == loadtest_system_prompt(PolicyConfig())


def test_a_plan_that_stays_invalid_raises_after_the_repair_turns() -> None:
    harness = _Scripted(["no block here", "still nothing"])
    with pytest.raises(PlannerError, match="no fenced JSON block"):
        asyncio.run(harness.plan_loadtest("ramp it", target=_TARGET, namespace="boutique"))
    assert len(harness.turns) == 2


def test_a_plan_for_another_target_is_refused() -> None:
    harness = _Scripted([_fenced(dict(_CAPACITY, target_id="prod"))], max_repair_turns=0)
    with pytest.raises(PlannerError, match="names target 'prod'"):
        asyncio.run(harness.plan_capacity("one fewer", target=_TARGET, namespace="boutique"))


def test_plan_capacity_and_plan_use_their_own_instructions() -> None:
    harness = _Scripted([_fenced(_CAPACITY), _fenced(_SPEC)])
    change = asyncio.run(harness.plan_capacity("one fewer", target=_TARGET, namespace="boutique"))
    experiment = asyncio.run(harness.plan("kill a pod", target=_TARGET, namespace="boutique"))
    assert isinstance(change, CapacitySpec) and isinstance(experiment, ExperimentSpec)
    assert harness.turns[0][1] == capacity_system_prompt(PolicyConfig())
    assert "Design one bounded replica change." in harness.turns[0][0]
    assert harness.turns[1][1] == PLANNER_SYSTEM_PROMPT


def test_the_experiment_prompt_quotes_the_policy_it_was_given() -> None:
    # `plan --kind experiment --policy FILE` used to be told 0.5 / 900 / 3600
    # whatever the file said, and its plans were then refused at pre-flight.
    strict = PolicyConfig(max_fault_ratio=0.2, max_fault_duration_seconds=120, max_ttl_seconds=600)
    harness = _Scripted([_fenced(_SPEC)], policy=strict)

    asyncio.run(harness.plan("kill a pod", target=_TARGET, namespace="boutique"))

    prompt = harness.turns[0][1]
    assert prompt == experiment_system_prompt(strict)
    for cap in ("fault.ratio <= 0.2", "duration_seconds <= 120", "ttl_seconds <= 600"):
        assert cap in prompt
    assert "<= 0.5" not in prompt and "<= 900" not in prompt


def test_the_harness_quotes_the_shipped_policy_by_default() -> None:
    assert PlannerHarness().policy == load_policy_config()
