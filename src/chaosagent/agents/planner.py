"""The Planner agent — LLM in, typed intent out, nothing else.

The planner runs on the same read-only MCP stack as the observer (OBSERVE-mode
gate), so it can inspect workloads and metrics while designing a test but
cannot change state. Its only output that matters is one fenced JSON block that
validates as the spec for the kind of test asked for — an
:class:`ExperimentSpec`, a :class:`LoadTestSpec` or a :class:`CapacitySpec`;
everything that changes the cluster still goes through resolve -> PolicyEngine
-> server-side dry-run -> executor downstream.

``claude_agent_sdk`` is optional (the ``agent`` extra) and imported lazily —
the ``extract_*`` functions and the prompts are SDK-free and testable without it.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Callable
from typing import TYPE_CHECKING, Any, TypeVar, cast

from pydantic import BaseModel, ValidationError

from chaosagent.agents.mcp_config import McpEndpoints, build_mcp_servers
from chaosagent.agents.permission import PermissionGate, RunMode
from chaosagent.capacity.spec import CapacitySpec
from chaosagent.config import load_policy_config
from chaosagent.domain.policy import PolicyConfig
from chaosagent.domain.targets import Target
from chaosagent.experiment.spec import ExperimentSpec
from chaosagent.loadtest.spec import LoadTestSpec

if TYPE_CHECKING:
    from claude_agent_sdk import ClaudeAgentOptions


#: The model the planner runs on unless ``--model`` / ``CHAOSAGENT_MODEL`` says
#: otherwise.
DEFAULT_PLANNER_MODEL = "claude-opus-4-8"

SpecT = TypeVar("SpecT", bound=BaseModel)
_ScopedSpecT = TypeVar("_ScopedSpecT", ExperimentSpec, LoadTestSpec, CapacitySpec)


class PlannerError(RuntimeError):
    """The planner did not produce a valid spec."""


def experiment_system_prompt(caps: PolicyConfig | None = None) -> str:
    """The experiment planner's instructions, with the caps the engine enforces."""
    caps = caps or PolicyConfig()
    return f"""\
You are the Planner agent of a chaos-engineering platform. You design ONE
experiment for the target and namespace you are given, using READ-ONLY tools
(Kubernetes / Prometheus / Grafana) to inspect what runs there and what its
steady state looks like. You cannot change state, and you must not try.

Hard caps — a deterministic policy engine and the cluster's admission layer
both enforce these, so exceeding them only gets the plan denied:
  * fault.ratio <= {caps.max_fault_ratio:g} (blast radius: the largest fraction of
    the matched pods one fault may hit)
  * fault.duration_seconds <= {caps.max_fault_duration_seconds} (the fault must
    self-revert within that window)
  * ttl_seconds <= {caps.max_ttl_seconds} (bounded lifetime for the whole experiment)
  * the experiment lands ONLY in the namespace you are given

Supported fault_type values and the parameter block each requires (set exactly
the matching block; pod faults take none):
  * pod_kill, pod_failure — no block
  * container_kill — no block, but fault.container_names must name a container
  * network_latency / network_loss / network_partition — block `network` with
    action delay / loss / partition (delay requires latency_ms; loss requires
    loss_percent; direction must stay "to" — target-side shaping is not
    supported; container_names is not accepted for network faults)
  * cpu_stress / memory_stress — block `stress` (cpu_stress requires
    cpu_workers; memory_stress requires memory_workers)
  * io_stress — block `io` with action latency or fault (volume_path is always
    required; latency requires delay_ms, fault requires errno)
  * dns_chaos — block `dns` (action error or random; at least one entry in
    patterns)
  * time_skew — block `time` (time_offset such as "-10m")

VM groups: when the target kind is vm_group, the namespace holds Chaos Mesh
PhysicalMachine objects (machines running chaosd), not pods. fault.selector
matches PhysicalMachine labels and fault.ratio is a fraction of the matched
machines. Only these fault types run on machines:
  * cpu_stress — block `stress` with cpu_workers AND cpu_load_percent
  * memory_stress — block `stress` with memory_size only (no memory_workers)
  * network_latency / network_loss / network_partition — block `network`; it
    must set device (the interface, e.g. "eth0") and destination (ONE IPv4
    address, CIDR or hostname the fault applies to); partition takes direction "to" or "from"
  * process_kill — block `process` with name (process name or PID) and signal
    9 or 15
container_names and load are not accepted on VM groups. Steady-state queries
read the machines' own metrics (e.g. node_exporter or the service they run).

Design guidance: pick a fault the workload should survive, and steady-state
hypotheses as PromQL threshold checks (e.g. available replicas >= 1, error
rate < 5%). Prefer conservative blast radii.

Output format: end your reply with exactly one fenced ```json code block
containing an ExperimentSpec object matching this JSON schema — no other JSON
blocks after it:

{json.dumps(ExperimentSpec.model_json_schema(), indent=2)}
"""


#: The experiment prompt at the engine's default caps. A harness quotes the
#: caps of the policy it was built with (see :meth:`PlannerHarness.plan`).
PLANNER_SYSTEM_PROMPT = experiment_system_prompt()

_READ_ONLY_PREAMBLE = """\
Use your READ-ONLY tools (Kubernetes / Prometheus / Grafana) to inspect what
runs in the namespace before you decide anything. You cannot change state, and
you must not try. If a tool is unavailable or a call is refused, carry on with
what you can read and say what you had to assume."""


def _output_contract(model: type[BaseModel]) -> str:
    return (
        "Output format: end your reply with exactly one fenced ```json code block\n"
        f"containing a {model.__name__} object matching this JSON schema — no other\n"
        "JSON blocks after it:\n\n"
        f"{json.dumps(model.model_json_schema(), indent=2)}\n"
    )


def loadtest_system_prompt(caps: PolicyConfig | None = None) -> str:
    """The load-test planner's instructions, with the caps the engine enforces."""
    caps = caps or PolicyConfig()
    return f"""\
You are the Planner agent of a chaos-engineering platform. You design ONE load
test for the target and namespace you are given. A load test ramps simulated
users at a workload in steps while its replica count, the response times its
users see and any extra conditions are watched, to answer a capacity question
such as "how many users can this hold before it has to scale?".

{_READ_ONLY_PREAMBLE}
You never write a load script: you fill in the spec, and a fixed, reviewed
script interprets it.

Hard caps — a deterministic policy engine and the cluster's admission layer
both enforce these, so exceeding them only gets the plan denied:
  * the profile peaks at no more than {caps.max_load_users} simulated users
  * the profile lasts no more than {caps.max_load_duration_seconds} seconds,
    every ramp and hold included
  * parallelism <= {caps.max_load_parallelism} (load-generator pods)
  * ttl_seconds <= {caps.max_ttl_seconds}, and it must cover baseline_seconds +
    start_timeout_seconds + the whole profile + one observe interval
  * every request URL addresses a Service in the namespace you are given, as
    http://<service>.<namespace>.svc:<port>/<path>; other namespaces and
    external hosts are refused
  * the load test runs ONLY in the namespace you are given

Design guidance:
  * workload — the Deployment or StatefulSet whose replica count answers the
    question (the one its autoscaler scales), never the Service. Look up the
    Service and port in front of it for the request URLs.
  * journey — a few requests a real user makes, in order. Prefer GETs that
    only read; leave out requests that create data or spend money unless the
    intent asks for them.
  * profile — for "how many users before it scales or breaks", use `staircase`.
    The answer is resolved to the nearest step and nothing below the first
    step can be measured: a test that scales or breaks inside its first step
    has answered nothing. So start well below where you expect it to scale (a
    handful of users unless the workload's current traffic says otherwise),
    prefer small steps to a high ceiling, and hold each step long enough for
    the autoscaler to react (at least 60 seconds for a
    HorizontalPodAutoscaler). Use explicit `steps` for a spike (one tall step,
    short ramp) or a soak (one long step).
  * slo — always declare one (p95_ms, max_error_rate, or both). It is the
    automatic stop, and where it breaks is the breaking point in the report.
  * stop_on_autoscale — true when the only question is when it has to scale;
    false to also see whether autoscaling keeps the SLO.
  * hypotheses — optional extra PromQL threshold checks that must hold before
    and during the load. Check that each query returns data now.

{_output_contract(LoadTestSpec)}"""


def capacity_system_prompt(caps: PolicyConfig | None = None) -> str:
    """The capacity planner's instructions, with the caps the engine enforces."""
    caps = caps or PolicyConfig()
    pct = f"{caps.max_replica_pct_change:.0%}"
    return f"""\
You are the Planner agent of a chaos-engineering platform. You design ONE
bounded replica change for the target and namespace you are given: a
Deployment or StatefulSet is scaled up or down by a small step, the steady
state is watched, and the change is reverted automatically if it does not hold.

{_READ_ONLY_PREAMBLE}

Hard caps — a deterministic policy engine and the cluster's admission layer
both enforce these, so exceeding them only gets the plan denied:
  * desired_replicas differs from the CURRENT replica count by at most {pct},
    and the way back must fit the same cap (4 -> 3 is fine at 50%; 4 -> 2 is
    refused because reverting 2 -> 4 would be +100%). Read the current count
    first.
  * desired_replicas >= 1 — scale-to-zero is refused
  * at least one steady-state hypothesis
  * ttl_seconds <= {caps.max_ttl_seconds}, and greater than baseline_seconds
    plus one observe interval
  * the change lands ONLY in the namespace you are given

Design guidance: move one step at a time. If a HorizontalPodAutoscaler manages
the workload it will fight a manual replica change, so say so and choose a
change inside its bounds. Hypotheses are PromQL threshold checks that describe
"still healthy" (available replicas, error rate, latency); check that each
query returns data now.

{_output_contract(CapacitySpec)}"""


# Fenced code blocks, optionally tagged (```json ... ``` or ``` ... ```).
_FENCED_RE = re.compile(r"```[a-zA-Z]*\s*\n(.*?)```", re.DOTALL)

_DISALLOWED_BUILTINS = ["Bash", "Write", "Edit", "NotebookEdit", "WebFetch"]


def _extract(text: str, model: type[SpecT]) -> SpecT:
    """Pull the spec out of the planner's reply (pure, SDK-free).

    Only the *last* fenced block is the answer (the prompt requires the reply to
    end with exactly one). If it does not validate we raise so the repair turn
    fires — reaching back to an earlier, superseded draft would silently execute
    a spec the model chose to retract.
    """
    blocks = _FENCED_RE.findall(text)
    if not blocks:
        raise PlannerError("planner reply contains no fenced JSON block")
    try:
        return model.model_validate_json(blocks[-1].strip())
    except ValidationError as exc:
        raise PlannerError(
            f"the final fenced block is not a valid {model.__name__}: {exc}"
        ) from exc


def extract_experiment_spec(text: str) -> ExperimentSpec:
    """The experiment the planner's reply ends with."""
    return _extract(text, ExperimentSpec)


def extract_loadtest_spec(text: str) -> LoadTestSpec:
    """The load test the planner's reply ends with."""
    return _extract(text, LoadTestSpec)


def extract_capacity_spec(text: str) -> CapacitySpec:
    """The replica change the planner's reply ends with."""
    return _extract(text, CapacitySpec)


def _check_scope(
    spec: ExperimentSpec | LoadTestSpec | CapacitySpec, target: Target, namespace: str
) -> None:
    """The spec must be for the target/namespace the planner was given — a
    mismatch is repairable, and downstream policy would refuse it anyway."""
    if spec.target_id != target.id:
        raise PlannerError(
            f"spec names target {spec.target_id!r} but the planner was given {target.id!r}"
        )
    if spec.namespace != namespace:
        raise PlannerError(
            f"spec lands in namespace {spec.namespace!r} but the planner was "
            f"confined to {namespace!r}"
        )


class PlannerHarness:
    """Turns natural-language intent into a validated, typed spec."""

    def __init__(
        self,
        endpoints: McpEndpoints | None = None,
        *,
        model: str = DEFAULT_PLANNER_MODEL,
        max_repair_turns: int = 1,
        policy: PolicyConfig | None = None,
    ) -> None:
        self.endpoints = endpoints or McpEndpoints.from_env()
        self.model = model
        self.max_repair_turns = max_repair_turns
        #: The caps quoted in every planner prompt — the same file the policy
        #: engine loads, so the planner is told the bounds it is held to.
        self.policy = policy if policy is not None else load_policy_config()
        self.gate = PermissionGate(mode=RunMode.OBSERVE)

    def build_options(self, system_prompt: str = PLANNER_SYSTEM_PROMPT) -> ClaudeAgentOptions:
        from claude_agent_sdk import ClaudeAgentOptions

        from chaosagent.agents.harness import build_can_use_tool

        mcp_servers = cast(Any, build_mcp_servers(self.endpoints, read_only=True))
        return ClaudeAgentOptions(
            model=self.model,
            system_prompt=system_prompt,
            mcp_servers=mcp_servers,
            can_use_tool=build_can_use_tool(self.gate),
            disallowed_tools=_DISALLOWED_BUILTINS,
            permission_mode="default",
        )

    async def plan(self, intent: str, *, target: Target, namespace: str) -> ExperimentSpec:
        """Design one chaos experiment."""
        return await self._plan(
            "Design one chaos experiment.",
            intent,
            target,
            namespace,
            experiment_system_prompt(self.policy),
            extract_experiment_spec,
        )

    async def plan_loadtest(self, intent: str, *, target: Target, namespace: str) -> LoadTestSpec:
        """Design one load test."""
        return await self._plan(
            "Design one load test.",
            intent,
            target,
            namespace,
            loadtest_system_prompt(self.policy),
            extract_loadtest_spec,
        )

    async def plan_capacity(self, intent: str, *, target: Target, namespace: str) -> CapacitySpec:
        """Design one bounded replica change."""
        return await self._plan(
            "Design one bounded replica change.",
            intent,
            target,
            namespace,
            capacity_system_prompt(self.policy),
            extract_capacity_spec,
        )

    async def _plan(
        self,
        task: str,
        intent: str,
        target: Target,
        namespace: str,
        system_prompt: str,
        extract: Callable[[str], _ScopedSpecT],
    ) -> _ScopedSpecT:
        """One planning turn plus up to ``max_repair_turns`` validation repairs."""
        prompt = (
            f"{task}\n"
            f"Intent: {intent}\n"
            f"Target id: {target.id} ({target.kind.value}, {target.provider}, "
            f"{target.environment.value})\n"
            f"Namespace: {namespace}\n"
        )
        reply = await self._query(prompt, system_prompt)
        for turn in range(self.max_repair_turns + 1):
            try:
                spec = extract(reply)
                _check_scope(spec, target, namespace)
                return spec
            except PlannerError as exc:
                if turn >= self.max_repair_turns:
                    raise
                reply = await self._query(
                    f"{prompt}\nYour previous reply was:\n{reply}\n\n"
                    f"It was rejected: {exc}\n"
                    "Reply again with exactly one corrected fenced ```json block.",
                    system_prompt,
                )
        raise PlannerError("unreachable")  # pragma: no cover

    async def _query(self, prompt: str, system_prompt: str = PLANNER_SYSTEM_PROMPT) -> str:
        """One SDK turn; streaming input is required when can_use_tool is set."""
        from claude_agent_sdk import AssistantMessage, TextBlock, query

        async def _stream() -> AsyncIterator[dict[str, Any]]:
            yield {"type": "user", "message": {"role": "user", "content": prompt}}

        chunks: list[str] = []
        async for message in query(prompt=_stream(), options=self.build_options(system_prompt)):
            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock):
                        chunks.append(block.text)
        return "\n".join(chunks)
