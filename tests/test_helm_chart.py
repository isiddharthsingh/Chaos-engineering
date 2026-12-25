"""The Helm chart installs exactly what config/ reviews — no more, no less.

The chart carries copies of the reviewed manifests (policies, RBAC rules, the
k6 script). The static tests here fail the build if a copy drifts; the rendered
tests (skipped when no ``helm`` binary is on PATH) check what an install would
actually apply.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from chaosagent import __version__
from chaosagent.execute.kubernetes import EXPERIMENTER_USER
from chaosagent.loadtest import SCENARIO_CONFIGMAP, SCENARIO_FILE, scenario_script

_ROOT = Path(__file__).resolve().parents[1]
_CHART = _ROOT / "deploy" / "helm" / "chaosagent"
_CONFIG = _ROOT / "config"
_KYVERNO = _CONFIG / "policies" / "kyverno"
_SYSTEM_NAMESPACE = "chaos-agent-system"
_HELM = shutil.which("helm")

needs_helm = pytest.mark.skipif(_HELM is None, reason="helm is not installed")


def _docs(text: str) -> list[dict[str, Any]]:
    return [doc for doc in yaml.safe_load_all(text) if doc]


def _config_docs(relative: str) -> list[dict[str, Any]]:
    return _docs((_CONFIG / relative).read_text())


def _one(docs: list[dict[str, Any]], kind: str, name: str, namespace: str | None = None) -> Any:
    found = [
        doc
        for doc in docs
        if doc["kind"] == kind
        and doc["metadata"]["name"] == name
        and (namespace is None or doc["metadata"].get("namespace") == namespace)
    ]
    assert len(found) == 1, f"expected one {kind}/{name} in {namespace}, found {len(found)}"
    return found[0]


# -- static: the chart's copies cannot drift ----------------------------------------


def test_the_chart_ships_every_admission_policy_byte_for_byte() -> None:
    reviewed = {path.name: path for path in _KYVERNO.rglob("*.yaml")}
    shipped = {path.name: path for path in (_CHART / "files" / "policies").glob("*.yaml")}
    assert len(reviewed) == len(list(_KYVERNO.rglob("*.yaml"))), "policy file names must be unique"
    assert set(shipped) == set(reviewed), "the chart must ship exactly the reviewed policies"
    for name, path in reviewed.items():
        assert shipped[name].read_bytes() == path.read_bytes(), f"{name} drifted from config/"


def test_the_chart_ships_the_native_policy_byte_for_byte() -> None:
    reviewed = {p.name: p.read_bytes() for p in (_CONFIG / "policies" / "native").glob("*.yaml")}
    shipped = {p.name: p.read_bytes() for p in (_CHART / "files" / "native").glob("*.yaml")}
    assert reviewed and shipped == reviewed


def test_the_chart_ships_the_packaged_k6_script() -> None:
    assert (_CHART / "files" / "scenario.js").read_text() == scenario_script()


@pytest.mark.parametrize(
    ("rules_file", "manifest", "kind"),
    [
        ("observer-rules.yaml", "rbac/01-observer-clusterrole.yaml", "ClusterRole"),
        ("experimenter-rules.yaml", "rbac/02-experimenter-role.yaml", "Role"),
        (
            "experimenter-machines-rules.yaml",
            "rbac/04-experimenter-machines.yaml",
            "ClusterRole",
        ),
    ],
)
def test_the_chart_grants_exactly_the_reviewed_rules(
    rules_file: str, manifest: str, kind: str
) -> None:
    shipped = yaml.safe_load((_CHART / "files" / "rbac" / rules_file).read_text())
    reviewed = next(doc for doc in _config_docs(manifest) if doc["kind"] == kind)["rules"]
    assert shipped == reviewed


def test_the_chart_version_is_the_package_version() -> None:
    chart = yaml.safe_load((_CHART / "Chart.yaml").read_text())
    assert chart["version"] == __version__ and chart["appVersion"] == __version__


def test_the_chart_never_templates_a_cluster_wide_write_binding() -> None:
    # Statically: the only ClusterRoleBindings in the templates are the
    # observer's (read-only) and the VM-group `use` grant, which writes nothing.
    bindings = sorted(
        path.name
        for path in (_CHART / "templates").glob("*.yaml")
        if "kind: ClusterRoleBinding" in path.read_text()
    )
    assert bindings == ["rbac-experimenter-machines.yaml", "rbac-observer.yaml"]
    machine_rules = yaml.safe_load(
        (_CHART / "files" / "rbac" / "experimenter-machines-rules.yaml").read_text()
    )
    assert {verb for rule in machine_rules for verb in rule["verbs"]} == {"use"}
    assert "cluster-admin" not in "".join(
        path.read_text() for path in (_CHART / "templates").glob("*")
    )


# -- rendered: what an install would apply --------------------------------------------


def _render(*sets: str, namespace: str = _SYSTEM_NAMESPACE, kyverno: bool = True) -> str:
    assert _HELM is not None
    command = [
        _HELM, "template", "chaosagent", str(_CHART),
        "--namespace", namespace, "--kube-version", "1.31.0",
    ]  # fmt: skip
    if kyverno:
        command += ["--api-versions", "kyverno.io/v1"]
    for value in sets:
        command += ["--set", value]
    result = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    return result.stdout


_BASE = ("target.environment=staging", "namespaces={shop,checkout}")


@pytest.fixture(scope="module")
def rendered() -> list[dict[str, Any]]:
    return _docs(_render(*_BASE, "prometheus.remoteWriteUrl=http://prom:9090/api/v1/write"))


@needs_helm
def test_the_rendered_policies_are_the_reviewed_policies(
    rendered: list[dict[str, Any]],
) -> None:
    reviewed = [doc for path in sorted(_KYVERNO.rglob("*.yaml")) for doc in _docs(path.read_text())]
    shipped = [doc for doc in rendered if doc["kind"] == "ClusterPolicy"]
    by_name = {doc["metadata"]["name"]: doc for doc in shipped}
    assert len(shipped) == len(reviewed) == len(by_name)
    for policy in reviewed:
        assert by_name[policy["metadata"]["name"]] == policy


@needs_helm
def test_the_rendered_native_policies_are_the_reviewed_ones(
    rendered: list[dict[str, Any]],
) -> None:
    for doc in _config_docs("policies/native/guardrails.yaml"):
        assert _one(rendered, doc["kind"], doc["metadata"]["name"]) == doc


@needs_helm
def test_each_namespace_gets_the_experimenter_role_and_nothing_wider(
    rendered: list[dict[str, Any]],
) -> None:
    reviewed = _config_docs("rbac/02-experimenter-role.yaml")
    role = next(doc for doc in reviewed if doc["kind"] == "Role")
    binding = next(doc for doc in reviewed if doc["kind"] == "RoleBinding")
    for namespace in ("shop", "checkout"):
        shipped_role = _one(rendered, "Role", "chaos-agent-experimenter", namespace)
        assert shipped_role["rules"] == role["rules"]
        shipped_binding = _one(rendered, "RoleBinding", "chaos-agent-experimenter", namespace)
        assert shipped_binding["roleRef"] == binding["roleRef"]
        assert shipped_binding["subjects"] == binding["subjects"]
    experimenter_bindings = [
        doc
        for doc in rendered
        if doc["kind"].endswith("RoleBinding")
        and any(subject["name"] == "agent-experimenter" for subject in doc["subjects"])
    ]
    assert {doc["kind"] for doc in experimenter_bindings} == {"RoleBinding"}
    assert {doc["metadata"]["namespace"] for doc in experimenter_bindings} == {"shop", "checkout"}


@needs_helm
def test_the_observer_and_runtime_rbac_match_config(rendered: list[dict[str, Any]]) -> None:
    observer = _config_docs("rbac/01-observer-clusterrole.yaml")
    for kind in ("ClusterRole", "ClusterRoleBinding"):
        reviewed = next(doc for doc in observer if doc["kind"] == kind)
        shipped = _one(rendered, kind, "chaos-agent-observer")
        for field in ("rules", "roleRef", "subjects"):
            assert shipped.get(field) == reviewed.get(field), f"{kind}.{field}"
    runtime = _config_docs("rbac/03-agent-runtime.yaml")
    for kind in ("Role", "RoleBinding"):
        reviewed = next(doc for doc in runtime if doc["kind"] == kind)
        shipped = _one(rendered, kind, "chaos-agent-runtime", _SYSTEM_NAMESPACE)
        for field in ("rules", "roleRef", "subjects"):
            assert shipped.get(field) == reviewed.get(field), f"{kind}.{field}"
    cluster_bindings = [doc for doc in rendered if doc["kind"] == "ClusterRoleBinding"]
    assert [doc["metadata"]["name"] for doc in cluster_bindings] == ["chaos-agent-observer"]


@needs_helm
def test_the_identities_are_the_ones_the_code_and_policies_name(
    rendered: list[dict[str, Any]],
) -> None:
    accounts = {
        (doc["metadata"]["namespace"], doc["metadata"]["name"])
        for doc in rendered
        if doc["kind"] == "ServiceAccount"
    }
    assert accounts == {
        (_SYSTEM_NAMESPACE, "agent-observer"),
        (_SYSTEM_NAMESPACE, "agent-experimenter"),
    }
    assert f"system:serviceaccount:{_SYSTEM_NAMESPACE}:agent-experimenter" == EXPERIMENTER_USER


@needs_helm
def test_each_namespace_gets_the_exact_script_the_agent_checks_for(
    rendered: list[dict[str, Any]],
) -> None:
    for namespace in ("shop", "checkout"):
        configmap = _one(rendered, "ConfigMap", SCENARIO_CONFIGMAP, namespace)
        assert configmap["data"][SCENARIO_FILE] == scenario_script()


@needs_helm
def test_the_deployment_is_single_hardened_and_runs_as_the_observer(
    rendered: list[dict[str, Any]],
) -> None:
    deployment = _one(rendered, "Deployment", "chaosagent", _SYSTEM_NAMESPACE)
    spec = deployment["spec"]
    assert spec["replicas"] == 1 and spec["strategy"] == {"type": "Recreate"}
    pod = spec["template"]["spec"]
    assert pod["serviceAccountName"] == "agent-observer"
    assert pod["terminationGracePeriodSeconds"] >= 60
    assert pod["securityContext"]["runAsNonRoot"] is True
    container = pod["containers"][0]
    assert container["image"] == f"chaosagent:{__version__}"
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
    }
    assert container["livenessProbe"]["httpGet"]["path"] == "/healthz"
    assert container["readinessProbe"]["httpGet"]["path"] == "/readyz"
    environment = {entry["name"]: entry.get("value") for entry in container["env"]}
    assert environment["CHAOSAGENT_ENVIRONMENT"] == "staging"
    assert environment["CHAOSAGENT_NAMESPACES"] == "shop,checkout"
    assert environment["CHAOSAGENT_TARGET_ID"] == "in-cluster"
    assert environment["CHAOSAGENT_K6_REMOTE_WRITE_URL"] == "http://prom:9090/api/v1/write"
    assert environment["CHAOSAGENT_DATA_DIR"] == "/var/lib/chaosagent"


@needs_helm
def test_the_token_is_a_mounted_secret_never_an_environment_variable(
    rendered: list[dict[str, Any]],
) -> None:
    secret = _one(rendered, "Secret", "chaosagent-api-token", _SYSTEM_NAMESPACE)
    assert len(secret["data"]["token"]) >= 48
    container = _one(rendered, "Deployment", "chaosagent")["spec"]["template"]["spec"]
    agent = container["containers"][0]
    assert "--token-file=/etc/chaosagent/auth/token" in agent["args"]
    assert not any("TOKEN" in entry["name"] for entry in agent["env"])
    auth = next(volume for volume in container["volumes"] if volume["name"] == "auth")
    assert auth["secret"]["secretName"] == "chaosagent-api-token"
    mount = next(mount for mount in agent["volumeMounts"] if mount["name"] == "auth")
    assert mount["readOnly"] is True


@needs_helm
def test_an_existing_secret_replaces_the_generated_one() -> None:
    docs = _docs(_render(*_BASE, "auth.existingSecret=my-token"))
    assert not [doc for doc in docs if doc["kind"] == "Secret"]
    volumes = _one(docs, "Deployment", "chaosagent")["spec"]["template"]["spec"]["volumes"]
    assert next(v for v in volumes if v["name"] == "auth")["secret"]["secretName"] == "my-token"


@needs_helm
def test_persistence_is_optional() -> None:
    def data_volume(docs: list[dict[str, Any]]) -> dict[str, Any]:
        volumes = _one(docs, "Deployment", "chaosagent")["spec"]["template"]["spec"]["volumes"]
        return next(volume for volume in volumes if volume["name"] == "data")

    ephemeral = _docs(_render(*_BASE))
    assert data_volume(ephemeral) == {"name": "data", "emptyDir": {}}
    assert not [doc for doc in ephemeral if doc["kind"] == "PersistentVolumeClaim"]

    persistent = _docs(_render(*_BASE, "persistence.enabled=true", "persistence.size=5Gi"))
    assert data_volume(persistent)["persistentVolumeClaim"] == {"claimName": "chaosagent-data"}
    claim = _one(persistent, "PersistentVolumeClaim", "chaosagent-data")
    assert claim["spec"]["resources"]["requests"]["storage"] == "5Gi"


@needs_helm
@pytest.mark.parametrize(
    ("sets", "kwargs", "reason"),
    [
        (("namespaces={shop}",), {}, "target.environment is required"),
        (("target.environment=production", "namespaces={shop}"), {}, "dev, staging, prod"),
        (("target.environment=dev",), {}, "namespaces is required"),
        (_BASE, {"namespace": "default"}, "must be installed in the chaos-agent-system"),
        (_BASE, {"kyverno": False}, "Kyverno is not installed"),
        (
            ("target.environment=dev", "namespaces={chaos-agent-system}"),
            {},
            "never experiments on itself",
        ),
        ((*_BASE, "machines.namespaces={shop}"), {}, "workloads or machines, not both"),
        (
            (*_BASE, "machines.namespaces={vms}", "machines.targetId=in-cluster"),
            {},
            "must differ from target.id",
        ),
    ],
)
def test_the_chart_refuses_an_unsafe_install(
    sets: tuple[str, ...], kwargs: dict[str, Any], reason: str
) -> None:
    with pytest.raises(RuntimeError, match=reason):
        _render(*sets, **kwargs)


@needs_helm
def test_a_vm_group_gets_the_namespaced_role_and_only_the_use_grant() -> None:
    rendered = _docs(_render(*_BASE, "machines.namespaces={vms}", "machines.provider=aws"))
    reviewed = _config_docs("rbac/02-experimenter-role.yaml")
    role = next(doc for doc in reviewed if doc["kind"] == "Role")
    assert _one(rendered, "Role", "chaos-agent-experimenter", "vms")["rules"] == role["rules"]
    machines = _config_docs("rbac/04-experimenter-machines.yaml")
    for kind in ("ClusterRole", "ClusterRoleBinding"):
        reviewed_doc = next(doc for doc in machines if doc["kind"] == kind)
        shipped = _one(rendered, kind, "chaos-agent-experimenter-machines")
        for field in ("rules", "roleRef", "subjects"):
            assert shipped.get(field) == reviewed_doc.get(field), f"{kind}.{field}"
    # A VM namespace holds PhysicalMachine objects, not a load-test target.
    assert not [
        doc
        for doc in rendered
        if doc["kind"] == "ConfigMap" and doc["metadata"].get("namespace") == "vms"
    ]
    deployment = _one(rendered, "Deployment", "chaosagent", _SYSTEM_NAMESPACE)
    environment = {
        entry["name"]: entry.get("value")
        for entry in deployment["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    assert environment["CHAOSAGENT_MACHINE_NAMESPACES"] == "vms"
    assert environment["CHAOSAGENT_MACHINES_TARGET_ID"] == "vms"
    assert environment["CHAOSAGENT_MACHINES_PROVIDER"] == "aws"


@needs_helm
def test_without_a_vm_group_there_is_no_cluster_wide_experimenter_grant(
    rendered: list[dict[str, Any]],
) -> None:
    names = {doc["metadata"]["name"] for doc in rendered if doc["kind"].startswith("Cluster")}
    assert "chaos-agent-experimenter-machines" not in names
    deployment = _one(rendered, "Deployment", "chaosagent", _SYSTEM_NAMESPACE)
    environment = {
        entry["name"] for entry in deployment["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    assert "CHAOSAGENT_MACHINE_NAMESPACES" not in environment
