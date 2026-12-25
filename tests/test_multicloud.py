"""Multi-cloud targets: EKS / AKS / GKE / on-prem clusters and AWS / Azure /
GCP / on-prem VM groups, each bound to the kube context that reaches it."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from chaosagent import cli
from chaosagent.domain.enums import EnvironmentTier, TargetKind
from chaosagent.domain.targets import CredentialRef, Target
from chaosagent.resolve import ContextConflictError, resolve_kube_context
from chaosagent.server import agent_cli
from chaosagent.server.backend import AgentBackend, AgentConfig
from chaosagent.server.cli import _machines
from chaosagent.server.runs import RunKind
from lifecycle_rig import experiment_spec
from server_rig import AGENT_TARGET, FakeFactory

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def _target(**overrides: Any) -> Target:
    base: dict[str, Any] = {
        "id": "cluster",
        "name": "A cluster",
        "kind": "kubernetes",
        "environment": "staging",
        "provider": "gke",
        "allowed_namespaces": ["shop"],
        "credential": {"service_account": "agent-experimenter"},
    }
    base.update(overrides)
    return Target.model_validate(base)


# -- providers and cloud identities ---------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "provider"),
    [("kubernetes", p) for p in ("eks", "aks", "gke", "kind", "onprem", "unknown")]
    + [("vm_group", p) for p in ("aws", "azure", "gcp", "onprem", "unknown")],
)
def test_each_kind_accepts_its_providers(kind: str, provider: str) -> None:
    assert _target(kind=kind, provider=provider).provider == provider


@pytest.mark.parametrize(
    ("kind", "provider"), [("kubernetes", "aws"), ("vm_group", "eks"), ("kubernetes", "openstack")]
)
def test_a_provider_that_does_not_fit_the_kind_is_refused(kind: str, provider: str) -> None:
    with pytest.raises(ValidationError, match="is not valid for a"):
        _target(kind=kind, provider=provider)


def test_each_cloud_names_its_own_workload_identity() -> None:
    gke = _target(
        credential={
            "service_account": "agent-experimenter",
            "gcp_service_account": "chaosagent@my-project.iam.gserviceaccount.com",
        }
    )
    assert gke.credential.clouds == {"gcp"}
    aks = _target(
        provider="aks",
        credential={
            "service_account": "agent-experimenter",
            "azure_client_id": "6F1A3C2E-0B4D-4E5F-8A9B-1C2D3E4F5A6B",
        },
    )
    assert aks.credential.clouds == {"azure"}
    # A copy-paste mistake hands the wrong identity to the wrong cloud: refused.
    with pytest.raises(ValidationError, match="cannot carry a aws workload identity"):
        _target(
            credential={
                "service_account": "agent-experimenter",
                "iam_role_arn": "arn:aws:iam::123456789012:role/chaosagent",
            }
        )


@pytest.mark.parametrize(
    "credential",
    [
        {"gcp_service_account": "not-an-email"},
        {"gcp_service_account": "chaosagent@gmail.com"},
        {"azure_client_id": "not-a-uuid"},
    ],
)
def test_cloud_identities_are_references_not_keys(credential: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        CredentialRef(service_account="agent-experimenter", **credential)


@pytest.mark.parametrize("path", sorted(EXAMPLES.glob("target-*.json")), ids=lambda p: p.name)
def test_every_example_target_is_valid(path: Path) -> None:
    target = Target.model_validate_json(path.read_text())
    assert target.is_chaos_capable


def test_the_examples_cover_every_cloud_for_clusters_and_vms() -> None:
    targets = [Target.model_validate_json(p.read_text()) for p in EXAMPLES.glob("target-*.json")]
    clusters = {t.provider for t in targets if t.kind is TargetKind.KUBERNETES}
    vms = {t.provider for t in targets if t.kind is TargetKind.VM_GROUP}
    assert {"eks", "aks", "gke"} <= clusters
    assert {"aws", "azure", "gcp"} <= vms


def test_a_vm_group_needs_a_namespace_scope_to_be_chaos_capable() -> None:
    assert not _target(kind="vm_group", provider="aws", allowed_namespaces=[]).is_chaos_capable
    assert _target(kind="vm_group", provider="aws", allowed_namespaces=["vms"]).is_chaos_capable


# -- the target's kube context -----------------------------------------------------------


def test_the_registered_context_is_the_default() -> None:
    target = _target(kube_context="gke_proj_us-central1_staging")
    assert resolve_kube_context(target, None) == "gke_proj_us-central1_staging"
    assert resolve_kube_context(target, "gke_proj_us-central1_staging") == (
        "gke_proj_us-central1_staging"
    )
    assert resolve_kube_context(_target(), "anything") == "anything"
    assert resolve_kube_context(_target(), None) is None


def test_a_context_that_disagrees_with_the_target_is_refused() -> None:
    target = _target(kube_context="gke_proj_us-central1_staging")
    with pytest.raises(ContextConflictError, match="does not reach target 'cluster'"):
        resolve_kube_context(target, "prod-cluster")


def _register(tmp_path: Path, **overrides: Any) -> Path:
    store = tmp_path / "targets.json"
    target_file = tmp_path / "target.json"
    target_file.write_text(_target(**overrides).model_dump_json())
    assert cli.main(["--store", str(store), "register", str(target_file)]) == 0
    return store


@pytest.mark.parametrize(
    ("command", "runner"),
    [
        (["run", "--spec", "s.json"], "run_experiment"),
        (["suite", "--spec", "s.yaml"], "run_suite_command"),
        (["scale", "--spec", "s.json"], "run_scale"),
        (["loadtest", "--spec", "s.json"], "run_loadtest"),
        (["recommend", "--namespace", "shop", "--workload", "deployment/web"], "run_recommend"),
    ],
)
def test_every_command_runs_against_the_targets_own_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: list[str], runner: str
) -> None:
    store = _register(tmp_path, kube_context="aks-staging")
    seen: list[Any] = []
    monkeypatch.setattr(cli, runner, lambda settings: seen.append(settings) or 0)
    assert cli.main(["--store", str(store), *command, "--target", "cluster"]) == 0
    assert seen[0].context == "aks-staging"


def test_the_cli_refuses_a_context_that_does_not_reach_the_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _register(tmp_path, kube_context="aks-staging")
    monkeypatch.setattr(cli, "run_experiment", lambda settings: pytest.fail("ran"))
    code = cli.main(
        ["--store", str(store), "run", "--target", "cluster", "--spec", "s.json",
         "--context", "aks-prod"]  # fmt: skip
    )
    assert code == 2
    assert "does not reach target 'cluster'" in capsys.readouterr().err


def test_list_shows_provider_and_context(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _register(tmp_path, kube_context="aks-staging", provider="aks")
    assert cli.main(["--store", str(store), "list"]) == 0
    out = capsys.readouterr().out
    assert "aks" in out and "aks-staging" in out


# -- the in-cluster agent's VM group -----------------------------------------------------


def _serve_args(**values: Any) -> argparse.Namespace:
    base = {"machine_namespace": None, "machines_target_id": None, "machines_provider": None}
    base.update(values)
    return argparse.Namespace(**base)


def test_the_agent_serves_a_vm_group_only_when_machine_namespaces_are_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("MACHINE_NAMESPACES", "MACHINES_TARGET_ID", "MACHINES_PROVIDER"):
        monkeypatch.delenv(f"CHAOSAGENT_{name}", raising=False)
    assert _machines(_serve_args(), AGENT_TARGET) is None
    group = _machines(_serve_args(machine_namespace=["vms"], machines_provider="aws"), AGENT_TARGET)
    assert isinstance(group, Target)
    assert (group.id, group.kind, group.provider) == ("vms", TargetKind.VM_GROUP, "aws")
    assert group.environment is AGENT_TARGET.environment  # one agent, one tier
    monkeypatch.setenv("CHAOSAGENT_MACHINE_NAMESPACES", "vms-a, vms-b")
    from_env = _machines(_serve_args(), AGENT_TARGET)
    assert isinstance(from_env, Target) and from_env.allowed_namespaces == ["vms-a", "vms-b"]


def test_a_namespace_holds_workloads_or_machines_not_both() -> None:
    overlap = _machines(_serve_args(machine_namespace=["boutique"]), AGENT_TARGET)
    assert isinstance(overlap, str) and "both" in overlap
    same_id = _machines(
        _serve_args(machine_namespace=["vms"], machines_target_id=AGENT_TARGET.id), AGENT_TARGET
    )
    assert isinstance(same_id, str) and "own target id" in same_id


def _machine_backend() -> AgentBackend:
    machines = Target(
        id="vms",
        name="VMs",
        kind=TargetKind.VM_GROUP,
        environment=AGENT_TARGET.environment,
        provider="gcp",
        allowed_namespaces=["vms"],
        credential=CredentialRef(service_account="agent-experimenter"),
    )
    return AgentBackend(AgentConfig(target=AGENT_TARGET, machines=machines), FakeFactory())


def test_the_agent_accepts_specs_for_its_cluster_and_its_vm_group() -> None:
    backend = _machine_backend()
    vm_spec = experiment_spec(target_id="vms", namespace="vms").model_dump(mode="json")
    assert backend.validate(RunKind.EXPERIMENT, vm_spec).document["target_id"] == "vms"
    cluster_spec = experiment_spec().model_dump(mode="json")
    del cluster_spec["target_id"]  # omitted: the cluster
    validated = backend.validate(RunKind.EXPERIMENT, cluster_spec)
    assert validated.document["target_id"] == AGENT_TARGET.id
    other = experiment_spec(target_id="elsewhere").model_dump(mode="json")
    with pytest.raises(ValueError, match="this agent serves 'kind-local' and 'vms'"):
        backend.validate(RunKind.EXPERIMENT, other)
    info = backend.info()
    assert info["machines"]["kind"] == "vm_group" and info["machines"]["namespaces"] == ["vms"]
    assert "vms" in backend.registry


def test_agent_plan_in_a_machine_namespace_plans_for_the_vm_group() -> None:
    info: dict[str, Any] = {
        "target": {"id": "c", "environment": "dev", "provider": "eks", "namespaces": ["shop"]},
        "machines": {
            "id": "vms",
            "kind": "vm_group",
            "environment": "dev",
            "provider": "aws",
            "namespaces": ["vms"],
        },
    }
    served = agent_cli._served_targets(info)
    assert not isinstance(served, str)
    assert [(t.id, t.kind) for t in served] == [
        ("c", TargetKind.KUBERNETES),
        ("vms", TargetKind.VM_GROUP),
    ]
    assert served[1].environment is EnvironmentTier.DEV
    # An agent from before providers were checked may report any text.
    older = {"target": {**info["target"], "provider": "k3s"}}
    from_older = agent_cli._served_targets(older)
    assert not isinstance(from_older, str) and from_older[0].provider == "unknown"
    info["machines"] = None
    only_cluster = agent_cli._served_targets(info)
    assert not isinstance(only_cluster, str) and len(only_cluster) == 1
    assert json.dumps(info)  # the info stays plain JSON


@pytest.mark.parametrize("path", sorted(EXAMPLES.glob("experiment-*.json")), ids=lambda p: p.name)
def test_every_example_experiment_composes_for_the_target_it_names(path: Path) -> None:
    from chaosagent.experiment import ExperimentSpec
    from chaosagent.faults import compose_for_target

    spec = ExperimentSpec.model_validate_json(path.read_text())
    examples = [Target.model_validate_json(p.read_text()) for p in EXAMPLES.glob("target-*.json")]
    targets = {t.id: t for t in examples}
    target = targets[spec.target_id]
    assert spec.namespace in target.allowed_namespaces
    cr = compose_for_target(
        spec.fault,
        target_kind=target.kind,
        namespace=spec.namespace,
        container_names=spec.fault.container_names,
    )
    expected_vm = target.kind is TargetKind.VM_GROUP
    assert (cr["kind"] == "PhysicalMachineChaos") is expected_vm
