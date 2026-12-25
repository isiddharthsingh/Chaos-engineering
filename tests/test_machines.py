"""VM groups: faults on machines running chaosd, through the same spine as pods.

A VM-group target is a namespace of Chaos Mesh PhysicalMachine objects. The
same ExperimentSpec is composed into a PhysicalMachineChaos instead of a pod
fault, and everything else (engine, gate, dry-run, observe, abort) is shared.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from chaosagent.domain.actions import FaultSpec
from chaosagent.domain.enums import EnvironmentTier, FaultType, TargetKind
from chaosagent.domain.targets import CredentialRef, Target
from chaosagent.execute.kubernetes import PLURALS
from chaosagent.experiment import ExperimentState, run_lifecycle
from chaosagent.faults import (
    VM_ACTIONS,
    UnsupportedFaultError,
    compose_for_target,
    compose_networkchaos,
    compose_physicalmachinechaos,
)
from fakes import FakeClock, FakeExecutor, ScriptedPrometheus
from lifecycle_rig import LOAD, QUERY, experiment_deps, experiment_spec

#: One valid fault per machine fault type, with the parameter block it needs.
VM_FAULTS: dict[FaultType, dict[str, Any]] = {
    FaultType.CPU_STRESS: {"stress": {"cpu_workers": 2, "cpu_load_percent": 80}},
    FaultType.MEMORY_STRESS: {"stress": {"memory_size": "256MB"}},
    FaultType.NETWORK_LATENCY: {
        "network": {
            "action": "delay",
            "latency_ms": 200,
            "jitter_ms": 20,
            "device": "eth0",
            "destination": "10.0.4.20",
        }
    },
    FaultType.NETWORK_LOSS: {
        "network": {
            "action": "loss",
            "loss_percent": 30,
            "device": "ens5",
            "destination": "db.internal",
        }
    },
    FaultType.NETWORK_PARTITION: {
        "network": {
            "action": "partition",
            "device": "eth0",
            "destination": "10.0.4.0/24",
            "direction": "from",
        }
    },
    FaultType.PROCESS_KILL: {"process": {"name": "nginx", "signal": 15}},
}


def _fault(fault_type: FaultType, **overrides: Any) -> FaultSpec:
    base: dict[str, Any] = {
        "fault_type": fault_type,
        "selector": {"app": "checkout"},
        "ratio": 0.5,
        "duration_seconds": 120,
        **VM_FAULTS.get(fault_type, {}),
    }
    base.update(overrides)
    return FaultSpec.model_validate(base)


def _vm(fault: FaultSpec) -> dict[str, Any]:
    return compose_physicalmachinechaos(fault, namespace="vms")


# -- the composer ---------------------------------------------------------------------


def test_every_machine_fault_type_has_a_composer_case() -> None:
    assert set(VM_FAULTS) == set(VM_ACTIONS)


@pytest.mark.parametrize("fault_type", list(VM_FAULTS))
def test_vm_faults_share_the_kyverno_compatible_skeleton(fault_type: FaultType) -> None:
    cr = _vm(_fault(fault_type))
    action = VM_ACTIONS[fault_type]
    assert cr["apiVersion"] == "chaos-mesh.org/v1alpha1"
    assert cr["kind"] == "PhysicalMachineChaos" and cr["kind"] in PLURALS
    assert cr["metadata"]["namespace"] == "vms"
    assert cr["metadata"]["labels"] == {"app.kubernetes.io/managed-by": "chaosagent"}
    spec = cr["spec"]
    assert spec["action"] == action and action in spec  # block keyed by the action
    # The admission caps: a bounded percentage of the matched machines, never
    # `all`, and a duration so the controller undoes it on its own.
    assert spec["mode"] == "fixed-percent" and spec["value"] == "50"
    assert spec["duration"] == "120s"
    # Only machines registered in the experiment's own namespace, never raw
    # chaosd endpoints (require-registered-machines denies both at admission).
    assert spec["selector"] == {"namespaces": ["vms"], "labelSelectors": {"app": "checkout"}}
    assert "address" not in spec


def test_parameter_blocks_use_the_crd_field_names_and_types() -> None:
    def params(fault_type: FaultType) -> Any:
        cr = _vm(_fault(fault_type))
        return cr["spec"][cr["spec"]["action"]]

    assert params(FaultType.CPU_STRESS) == {"workers": 2, "load": 80}
    assert params(FaultType.MEMORY_STRESS) == {"size": "256MB"}
    assert params(FaultType.NETWORK_LATENCY) == {
        "device": "eth0",
        "ip-address": "10.0.4.20",
        "latency": "200ms",
        "jitter": "20ms",
    }
    assert params(FaultType.NETWORK_LOSS) == {
        "device": "ens5",
        "hostname": "db.internal",
        "percent": "30",
    }
    assert params(FaultType.NETWORK_PARTITION) == {
        "device": "eth0",
        "ip-address": "10.0.4.0/24",
        "direction": "from",
    }
    assert params(FaultType.PROCESS_KILL) == {"process": "nginx", "signal": 15}


@pytest.mark.parametrize(
    "fault_type",
    [FaultType.POD_KILL, FaultType.CONTAINER_KILL, FaultType.IO_STRESS, FaultType.TIME_SKEW],
)
def test_pod_only_faults_are_refused_on_machines(fault_type: FaultType) -> None:
    extra: dict[str, Any] = {
        FaultType.IO_STRESS: {"io": {"action": "latency", "volume_path": "/d", "delay_ms": 5}},
        FaultType.TIME_SKEW: {"time": {"time_offset": "-10m"}},
    }.get(fault_type, {})
    with pytest.raises(UnsupportedFaultError, match="cannot run on a VM group"):
        _vm(_fault(fault_type, **extra))


@pytest.mark.parametrize(
    ("fault_type", "network", "message"),
    [
        (FaultType.NETWORK_LOSS, {"action": "loss", "loss_percent": 50, "device": "eth0"},
         "must name its destination"),
        (FaultType.NETWORK_LOSS, {"action": "loss", "loss_percent": 50, "destination": "1.2.3.4"},
         "must name the interface"),
        (FaultType.NETWORK_PARTITION,
         {"action": "partition", "device": "eth0", "destination": "1.2.3.4", "direction": "both"},
         "not 'both'"),
        (FaultType.NETWORK_LATENCY,
         {"action": "delay", "latency_ms": 5, "device": "eth0", "destination": "1.2.3.4",
          "direction": "from"},
         "outgoing traffic only"),
        (FaultType.NETWORK_LATENCY,
         {"action": "loss", "loss_percent": 5, "device": "eth0", "destination": "1.2.3.4"},
         "maps to network action 'delay'"),
    ],
)  # fmt: skip
def test_vm_network_faults_must_be_scoped(
    fault_type: FaultType, network: dict[str, Any], message: str
) -> None:
    # On all of a machine's traffic a loss or partition would also cut off the
    # controller that has to reach chaosd to undo it.
    with pytest.raises(ValueError, match=message):
        _vm(_fault(fault_type, network=network))


def test_vm_stress_needs_the_parameters_chaosd_needs() -> None:
    with pytest.raises(ValueError, match="cpu_workers and cpu_load_percent"):
        _vm(_fault(FaultType.CPU_STRESS, stress={"cpu_workers": 2}))
    with pytest.raises(ValueError, match="memory_size only"):
        _vm(_fault(FaultType.MEMORY_STRESS, stress={"memory_workers": 1, "memory_size": "1GB"}))
    with pytest.raises(ValueError, match="requires stress.memory_size"):
        _vm(_fault(FaultType.MEMORY_STRESS, stress={}))


def test_an_empty_selector_is_refused_on_machines_too() -> None:
    with pytest.raises(ValueError, match="selector is empty"):
        _vm(_fault(FaultType.CPU_STRESS, selector={}))


@pytest.mark.parametrize(
    "destination",
    [
        "0.0.0.0/0", "::/0", "not a host!", "-bad.example",
        # All traffic in two halves, and anything else wider than a /8.
        "0.0.0.0/1", "128.0.0.0/1", "10.0.0.0/7", "0.0.0.0/128.0.0.0",
        # chaosd's network faults are IPv4 only.
        "2001:db8::1", "2001:db8::/64", "fe80::1%eth0",
        # Mistyped addresses that would otherwise read as hostnames.
        "10.0.0.300", "1.2.3", "0", "db.300",
    ],
)  # fmt: skip
def test_destination_names_one_host(destination: str) -> None:
    with pytest.raises(ValidationError):
        _fault(
            FaultType.NETWORK_LOSS,
            network={"action": "loss", "loss_percent": 5, "device": "eth0",
                     "destination": destination},
        )  # fmt: skip


@pytest.mark.parametrize(
    ("destination", "sent"),
    [
        ("10.0.4.20", "10.0.4.20"),
        ("10.0.4.0/24", "10.0.4.0/24"),
        ("10.0.0.0/8", "10.0.0.0/8"),
        ("10.0.4.0/255.255.255.0", "10.0.4.0/24"),
        ("db.internal", "db.internal"),
        ("db-1.eu-west-1.example.com", "db-1.eu-west-1.example.com"),
    ],
)
def test_destination_is_sent_in_a_form_chaosd_reads(destination: str, sent: str) -> None:
    fault = _fault(
        FaultType.NETWORK_LOSS,
        network={"action": "loss", "loss_percent": 5, "device": "eth0",
                 "destination": destination},
    )  # fmt: skip
    assert fault.network is not None and fault.network.destination == sent


@pytest.mark.parametrize("name", ["nginx; rm -rf /", "a b", "$(id)", ""])
def test_process_names_carry_no_shell_syntax(name: str) -> None:
    with pytest.raises(ValidationError):
        _fault(FaultType.PROCESS_KILL, process={"name": name})


def test_process_kill_takes_sigkill_or_sigterm_only() -> None:
    assert _fault(FaultType.PROCESS_KILL, process={"name": "1234"}).process is not None
    with pytest.raises(ValidationError):
        _fault(FaultType.PROCESS_KILL, process={"name": "nginx", "signal": 19})


def test_pod_network_faults_refuse_the_machine_only_knobs() -> None:
    fault = _fault(
        FaultType.NETWORK_LATENCY,
        network={"action": "delay", "latency_ms": 100, "device": "eth0"},
    )
    with pytest.raises(ValueError, match="VM-group targets only"):
        compose_networkchaos(fault, namespace="boutique")


# -- dispatch: the registered target decides pods or machines ------------------------


def test_the_target_kind_picks_the_engine_kind() -> None:
    fault = _fault(FaultType.CPU_STRESS)
    pod = compose_for_target(fault, target_kind=TargetKind.KUBERNETES, namespace="boutique")
    vm = compose_for_target(fault, target_kind=TargetKind.VM_GROUP, namespace="vms")
    assert (pod["kind"], vm["kind"]) == ("StressChaos", "PhysicalMachineChaos")
    with pytest.raises(UnsupportedFaultError, match="cloud_account"):
        compose_for_target(fault, target_kind=TargetKind.CLOUD_ACCOUNT, namespace="x")
    with pytest.raises(ValueError, match="no containers"):
        compose_for_target(
            fault, target_kind=TargetKind.VM_GROUP, namespace="vms", container_names=("app",)
        )


# -- the lifecycle: the same state machine drives a VM fault --------------------------


VM_TARGET = Target(
    id="aws-vms",
    name="Checkout VMs",
    kind=TargetKind.VM_GROUP,
    environment=EnvironmentTier.STAGING,
    provider="aws",
    allowed_namespaces=["vms"],
    credential=CredentialRef(service_account="agent-experimenter"),
)


def _vm_spec(**overrides: object) -> Any:
    fault = {
        "fault_type": "cpu_stress",
        "selector": {"app": "checkout"},
        "ratio": 0.5,
        "duration_seconds": 60,
        "stress": {"cpu_workers": 1, "cpu_load_percent": 90},
    }
    return experiment_spec(target_id="aws-vms", namespace="vms", fault=fault, **overrides)


def _vm_deps(metrics: ScriptedPrometheus, **kwargs: Any) -> Any:
    deps = experiment_deps(metrics, **kwargs)
    deps.registry.register(VM_TARGET)
    return deps


def test_a_vm_experiment_runs_the_full_lifecycle_on_a_physicalmachinechaos() -> None:
    clock = FakeClock()
    executor = FakeExecutor(clock=clock)
    run = run_lifecycle(
        _vm_spec(), _vm_deps(ScriptedPrometheus({QUERY: [3.0]}), clock=clock, executor=executor)
    )
    assert run.state is ExperimentState.DONE, run.failure_reason
    assert [cr["kind"] for cr in executor.dry_runs] == ["PhysicalMachineChaos"]
    (applied,) = executor.applied
    assert applied.kind == "PhysicalMachineChaos" and applied.namespace == "vms"
    assert executor.deleted == [applied]  # rolled back like any fault


def test_a_vm_experiment_auto_aborts_on_a_breach() -> None:
    clock = FakeClock()
    executor = FakeExecutor(clock=clock)
    # Baseline holds (3 samples at the default 5s interval / 10s window), then breaks.
    metrics = ScriptedPrometheus({QUERY: [3.0, 3.0, 3.0, 0.0]})
    run = run_lifecycle(_vm_spec(), _vm_deps(metrics, clock=clock, executor=executor))
    assert run.aborted and run.abort_reason is not None
    assert executor.deleted and executor.deleted[0].kind == "PhysicalMachineChaos"


def test_a_vm_experiment_outside_an_opted_in_namespace_is_denied_before_any_write() -> None:
    executor = FakeExecutor()
    run = run_lifecycle(
        _vm_spec(),
        _vm_deps(ScriptedPrometheus({QUERY: [3.0]}), executor=executor, chaos_enabled=False),
    )
    assert run.state is ExperimentState.FAILED
    assert "require-chaos-namespace" in (run.failure_reason or "")
    assert executor.dry_runs == [] and executor.applied == []


def test_a_pod_only_fault_against_a_vm_group_fails_preflight() -> None:
    executor = FakeExecutor()
    spec = experiment_spec(target_id="aws-vms", namespace="vms")  # pod_kill
    run = run_lifecycle(spec, _vm_deps(ScriptedPrometheus({QUERY: [3.0]}), executor=executor))
    assert run.state is ExperimentState.FAILED and run.failed_from is ExperimentState.PREFLIGHT
    assert "cannot run on a VM group" in (run.failure_reason or "")
    assert executor.applied == []


def test_load_during_a_vm_fault_is_refused() -> None:
    executor = FakeExecutor()
    run = run_lifecycle(
        _vm_spec(load=LOAD), _vm_deps(ScriptedPrometheus({QUERY: [3.0]}), executor=executor)
    )
    assert run.state is ExperimentState.FAILED
    assert "remove spec.load" in (run.failure_reason or "")
    assert executor.dry_runs == []
