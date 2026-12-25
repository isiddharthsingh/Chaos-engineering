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
from chaosagent.domain.enums import FaultType
from chaosagent.faults import (
    compose_networkchaos,
)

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
