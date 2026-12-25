"""Compose Chaos Mesh ``PhysicalMachineChaos`` CRs for VM-group targets.

A VM group is a set of machines running ``chaosd``, each registered as a
``PhysicalMachine`` object in one namespace. A fault against them is a Chaos
Mesh CR like any other: the controller reaches each selected machine's chaosd
and undoes the fault when ``spec.duration`` ends or the CR is deleted. That is
why VMs need no separate execution path — the CR goes through the same policy
engine, permission gate, Kyverno dry-run, observe loop and abort delete as a
pod fault.

Pure functions, Kyverno-compatible by construction (via ``base_chaos_cr``):
``mode: fixed-percent`` over the matched machines, ``duration`` always set,
and the selector confined to the experiment's own namespace. The CR never sets
``spec.address`` (raw chaosd endpoints), which would bypass the PhysicalMachine
registry and the namespace opt-in; ``require-registered-machines`` refuses it
at admission as well.

Field names follow the PhysicalMachineChaos CRD: the parameter block is keyed
by the action name (``stress-cpu``, ``network-delay``, ...), durations and
percentages are strings, worker counts and signals are integers.
"""

from __future__ import annotations

import ipaddress
from typing import Any

from chaosagent.domain.actions import FaultSpec, NetworkFault, StressFault
from chaosagent.domain.enums import FaultType
from chaosagent.faults.chaosmesh import UnsupportedFaultError, base_chaos_cr

KIND = "PhysicalMachineChaos"

#: FaultType -> PhysicalMachineChaos spec.action. Anything else has no machine
#: mapping and is refused, so intent never silently degrades.
VM_ACTIONS: dict[FaultType, str] = {
    FaultType.CPU_STRESS: "stress-cpu",
    FaultType.MEMORY_STRESS: "stress-mem",
    FaultType.NETWORK_LATENCY: "network-delay",
    FaultType.NETWORK_LOSS: "network-loss",
    FaultType.NETWORK_PARTITION: "network-partition",
    FaultType.PROCESS_KILL: "process",
}

#: FaultType -> the NetworkFault.action it must declare.
_NETWORK_ACTIONS: dict[FaultType, str] = {
    FaultType.NETWORK_LATENCY: "delay",
    FaultType.NETWORK_LOSS: "loss",
    FaultType.NETWORK_PARTITION: "partition",
}


def _stress_cpu(stress: StressFault) -> dict[str, Any]:
    if stress.memory_workers is not None or stress.memory_size is not None:
        raise ValueError("cpu_stress does not accept memory stressor parameters")
    if stress.cpu_workers is None or stress.cpu_load_percent is None:
        # chaosd requires both: how many stress-ng workers, and how hard each runs.
        raise ValueError("cpu_stress on a VM requires stress.cpu_workers and cpu_load_percent")
    return {"workers": stress.cpu_workers, "load": stress.cpu_load_percent}


def _stress_mem(stress: StressFault) -> dict[str, Any]:
    if stress.cpu_workers is not None or stress.cpu_load_percent is not None:
        raise ValueError("memory_stress does not accept cpu stressor parameters")
    if stress.memory_workers is not None:
        raise ValueError(
            "memory_stress on a VM takes memory_size only (chaosd's stress-mem has "
            "no worker count); remove memory_workers"
        )
    if stress.memory_size is None:
        raise ValueError("memory_stress on a VM requires stress.memory_size (e.g. '256MB')")
    return {"size": stress.memory_size}


def _destination(network: NetworkFault) -> dict[str, str]:
    """The one host the fault affects, as chaosd's ``ip-address`` or ``hostname``."""
    if network.destination is None:
        raise ValueError(
            "a network fault on a VM must name its destination (an IP, CIDR or "
            "hostname): on all of the machine's traffic it would also cut the "
            "controller off from the chaosd that has to undo it"
        )
    try:
        ipaddress.ip_network(network.destination, strict=False)
    except ValueError:
        return {"hostname": network.destination}
    return {"ip-address": network.destination}


def _network(fault_type: FaultType, network: NetworkFault) -> dict[str, Any]:
    expected = _NETWORK_ACTIONS[fault_type]
    if network.action != expected:
        raise ValueError(
            f"{fault_type.value} maps to network action {expected!r}, "
            f"but the network block says {network.action!r}"
        )
    if network.device is None:
        raise ValueError(
            "a network fault on a VM must name the interface it applies to "
            "(network.device, e.g. 'eth0')"
        )
    block: dict[str, Any] = {"device": network.device, **_destination(network)}
    if expected == "partition":
        if network.direction == "both":
            raise ValueError("network partition on a VM takes direction 'to' or 'from', not 'both'")
        block["direction"] = network.direction
        return block
    if network.direction != "to":
        raise ValueError(
            f"network {expected} on a VM shapes outgoing traffic only; use direction 'to'"
        )
    if expected == "delay":
        if network.latency_ms is None:
            raise ValueError("network delay requires latency_ms")
        block["latency"] = f"{network.latency_ms}ms"
        if network.jitter_ms:
            block["jitter"] = f"{network.jitter_ms}ms"
    else:
        if network.loss_percent is None:
            raise ValueError("network loss requires loss_percent")
        block["percent"] = f"{network.loss_percent:g}"
    if network.correlation_percent:
        block["correlation"] = f"{network.correlation_percent:g}"
    return block


def compose_physicalmachinechaos(
    fault: FaultSpec,
    *,
    namespace: str,
    name: str | None = None,
) -> dict[str, Any]:
    """Compose a Chaos Mesh ``PhysicalMachineChaos`` CR for a VM-group fault."""
    action = VM_ACTIONS.get(fault.fault_type)
    if action is None:
        supported = ", ".join(fault_type.value for fault_type in VM_ACTIONS)
        raise UnsupportedFaultError(
            f"fault type {fault.fault_type.value!r} cannot run on a VM group; "
            f"supported on VMs: {supported}"
        )
    params: dict[str, Any]
    if fault.fault_type is FaultType.CPU_STRESS and fault.stress is not None:
        params = _stress_cpu(fault.stress)
    elif fault.fault_type is FaultType.MEMORY_STRESS and fault.stress is not None:
        params = _stress_mem(fault.stress)
    elif fault.fault_type in _NETWORK_ACTIONS and fault.network is not None:
        params = _network(fault.fault_type, fault.network)
    elif fault.fault_type is FaultType.PROCESS_KILL and fault.process is not None:
        params = {"process": fault.process.name, "signal": fault.process.signal}
    else:  # pragma: no cover - FaultSpec's validator guarantees the block
        raise ValueError(f"{fault.fault_type.value} is missing its parameter block")
    cr = base_chaos_cr(KIND, action, fault, namespace=namespace, name=name)
    cr["spec"]["action"] = action
    cr["spec"][action] = params
    return cr
