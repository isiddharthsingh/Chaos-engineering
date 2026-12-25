"""Structural + safety validation of the shipped K8s manifests.

No cluster required: we parse every YAML doc under config/ and assert the
guardrail invariants hold statically. This is what keeps the in-cluster
enforcement layer honest without a live Kyverno install.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from chaosagent.config import load_policy_config
from chaosagent.faults import VM_ACTIONS

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"
RBAC_DIR = CONFIG_DIR / "rbac"
KYVERNO_DIR = CONFIG_DIR / "policies" / "kyverno"


def _docs(path: Path) -> list[dict]:
    return [d for d in yaml.safe_load_all(path.read_text()) if d]


def _all_manifests() -> list[tuple[Path, dict]]:
    out: list[tuple[Path, dict]] = []
    for path in sorted(CONFIG_DIR.rglob("*.yaml")):
        if path.name == "engine.yaml":  # policy config, not a manifest
            continue
        for doc in _docs(path):
            out.append((path, doc))
    return out


def test_every_manifest_has_apiversion_and_kind() -> None:
    manifests = _all_manifests()
    assert manifests, "expected manifests under config/"
    for path, doc in manifests:
        assert "apiVersion" in doc, f"{path}: missing apiVersion"
        assert "kind" in doc, f"{path}: missing kind"
        assert doc.get("metadata", {}).get("name"), f"{path}: missing metadata.name"


def test_observer_role_is_read_only() -> None:
    # The observer tier must never hold a write verb — that is its whole point.
    write_verbs = {"create", "update", "patch", "delete", "deletecollection", "*"}
    checked = 0
    for path, doc in _all_manifests():
        if doc.get("kind") == "ClusterRole" and "observer" in doc["metadata"]["name"]:
            checked += 1
            for rule in doc.get("rules", []):
                verbs = {v.lower() for v in rule.get("verbs", [])}
                assert not (verbs & write_verbs), f"{path}: observer has write verb {verbs}"
    assert checked, "no observer ClusterRole found — test would pass vacuously"


def test_no_cluster_admin_binding() -> None:
    for path, doc in _all_manifests():
        if doc.get("kind") in ("ClusterRoleBinding", "RoleBinding"):
            role = doc.get("roleRef", {}).get("name", "")
            assert role != "cluster-admin", f"{path}: binds cluster-admin"


def _cluster_roles() -> dict[str, dict]:
    return {
        doc["metadata"]["name"]: doc
        for _, doc in _all_manifests()
        if doc.get("kind") == "ClusterRole"
    }


def test_experimenter_write_is_namespaced_only() -> None:
    # The experimenter's write grants must come from a namespaced Role bound by a
    # RoleBinding — never a ClusterRoleBinding. That is the namespace-scope
    # boundary. The one cluster-wide binding it may hold is Chaos Mesh's `use`
    # on physicalmachinechaos (VM groups), which is not a write verb at all.
    saw_role_binding = False
    roles = _cluster_roles()
    for path, doc in _all_manifests():
        if doc.get("kind") == "ClusterRoleBinding":
            names = {s.get("name") for s in doc.get("subjects", [])}
            if "agent-experimenter" in names:
                rules = roles[doc["roleRef"]["name"]]["rules"]
                assert rules == [
                    {
                        "apiGroups": ["chaos-mesh.org"],
                        "resources": ["physicalmachinechaos"],
                        "verbs": ["use"],
                    }
                ], f"{path}: experimenter must not have a cluster-wide write binding"
        if doc.get("kind") == "RoleBinding":
            names = {s.get("name") for s in doc.get("subjects", [])}
            if "agent-experimenter" in names:
                saw_role_binding = True
    assert saw_role_binding, "expected a namespaced RoleBinding for agent-experimenter"


def test_machine_fault_grant_ships_with_its_gates() -> None:
    # Gate before grant: the experimenter may create PhysicalMachineChaos only
    # because every chaos admission policy matches that kind, and
    # require-registered-machines confines it to machines registered in the
    # fault's own namespace (no raw chaosd addresses, no other namespaces).
    role = next(
        d for d in _docs(RBAC_DIR / "02-experimenter-role.yaml") if d["kind"] == "Role"
    )
    granted = {r for rule in role["rules"] for r in rule.get("resources", [])}
    assert "physicalmachinechaos" in granted
    assert "physicalmachines" not in granted, "the agent must not register machines itself"
    for name in ("require-chaos-namespace", "cap-blast-radius", "require-experiment-ttl"):
        policy = next(
            d for d in _docs(KYVERNO_DIR / "chaos" / f"{name}.yaml") if d["kind"] == "ClusterPolicy"
        )
        for rule in policy["spec"]["rules"]:
            kinds = rule["match"]["any"][0]["resources"]["kinds"]
            assert "PhysicalMachineChaos" in kinds, f"{name}/{rule['name']} must match VM faults"
    machines = next(
        d
        for d in _docs(KYVERNO_DIR / "chaos" / "require-registered-machines.yaml")
        if d["kind"] == "ClusterPolicy"
    )
    rules = {rule["name"]: rule for rule in machines["spec"]["rules"]}
    assert set(rules) == {
        "no-direct-chaosd-addresses",
        "machines-in-own-namespace-only",
        "allowed-machine-actions-only",
        "no-commands-or-raw-options",
    }
    conditions = {}
    for name, rule in rules.items():
        # Unscoped on purpose: the agent may create Schedules and Workflows, and
        # Chaos Mesh's own identity creates the machine fault inside those.
        assert rule["match"] == {
            "any": [
                {
                    "resources": {
                        "kinds": ["PhysicalMachineChaos"],
                        "operations": ["CREATE", "UPDATE"],
                    }
                }
            ]
        }
        assert "exclude" not in rule
        conditions[name] = rule["validate"]["deny"]["conditions"]["any"]

    def refuses_any(rule: str, field: str) -> bool:
        return any(
            f"length(request.object.spec.{field} ||" in c["key"]
            and c["operator"] == "GreaterThan"
            and c["value"] == 0
            for c in conditions[rule]
        )

    # Every way a CR can name a machine outside its own namespace.
    assert refuses_any("no-direct-chaosd-addresses", "address")
    assert refuses_any("machines-in-own-namespace-only", "selector.physicalMachines")
    assert any(
        c["operator"] == "AnyNotIn" and c["value"] == ["{{ request.namespace }}"]
        for c in conditions["machines-in-own-namespace-only"]
    )
    # chaosd runs as root: nothing may hand it a command or raw stress-ng flags.
    assert refuses_any("no-commands-or-raw-options", "process.recoverCmd")
    assert refuses_any("no-commands-or-raw-options", '"stress-cpu".options')
    assert refuses_any("no-commands-or-raw-options", '"stress-mem".options')
    # Anti-drift: admission allows exactly the actions the composer can emit.
    (action,) = conditions["allowed-machine-actions-only"]
    assert action["operator"] == "AnyNotIn"
    assert sorted(action["value"]) == sorted(VM_ACTIONS.values())


def test_no_fault_can_be_sent_to_another_cluster() -> None:
    # Every Chaos Mesh kind with a spec.remoteCluster field (2.8.10 CRDs), not
    # only the ones the experimenter may create: it may create Schedules and
    # Workflows, and Chaos Mesh's own identity creates whatever kind is inside.
    policy = next(
        d
        for d in _docs(KYVERNO_DIR / "chaos" / "require-local-cluster.yaml")
        if d["kind"] == "ClusterPolicy"
    )
    assert policy["spec"]["validationFailureAction"] == "Enforce"
    (rule,) = policy["spec"]["rules"]
    assert "exclude" not in rule
    (match,) = rule["match"]["any"]
    assert set(match) == {"resources"}, "must bind every identity, not just the agent"
    assert set(match["resources"]["kinds"]) == {
        "AWSChaos", "AzureChaos", "BlockChaos", "DNSChaos", "GCPChaos", "HTTPChaos", "IOChaos",
        "JVMChaos", "KernelChaos", "NetworkChaos", "PhysicalMachineChaos", "PodChaos",
        "StressChaos", "TimeChaos",
    }  # fmt: skip
    (condition,) = rule["validate"]["deny"]["conditions"]["any"]
    assert "length(request.object.spec.remoteCluster ||" in condition["key"]
    assert (condition["operator"], condition["value"]) == ("GreaterThan", 0)


def _native(name: str) -> dict[str, Any]:
    docs = _docs(CONFIG_DIR / "policies" / "native" / "guardrails.yaml")
    binding = next(
        d
        for d in docs
        if d["kind"] == "ValidatingAdmissionPolicyBinding" and d["spec"]["policyName"] == name
    )
    # Bound to the whole cluster, refusing (not just warning).
    assert binding["spec"] == {"policyName": name, "validationActions": ["Deny"]}
    policy = next(
        d
        for d in docs
        if d["kind"] == "ValidatingAdmissionPolicy" and d["metadata"]["name"] == name
    )
    spec: dict[str, Any] = policy["spec"]
    assert spec["failurePolicy"] == "Fail"
    return spec


@pytest.mark.parametrize(
    "path",
    sorted([*(KYVERNO_DIR / "chaos").glob("*.yaml"), *(KYVERNO_DIR / "load").glob("*.yaml")]),
    ids=lambda path: path.stem,
)
def test_no_policy_can_refuse_to_stop_a_fault(path: Path) -> None:
    # A rule that names no operations also matches DELETE, judged against the
    # object being deleted: it would refuse the rollback of a running fault.
    policies = [d for d in _docs(path) if d["kind"] == "ClusterPolicy"]
    assert policies
    for policy in policies:
        for rule in policy["spec"]["rules"]:
            for clause in rule["match"]["any"]:
                operations = clause["resources"].get("operations")
                assert operations, f"{rule['name']} names no operations"
                assert "DELETE" not in operations, rule["name"]


def test_the_api_server_itself_enforces_the_fault_guardrails() -> None:
    # Kyverno publishes an empty rule list for a few seconds when it starts after
    # a long outage, and the API server then admits everything. These policies
    # run inside the API server and do not depend on Kyverno at all.
    config = load_policy_config()
    spec = _native("chaosagent-fault-guardrails")
    rules = spec["matchConstraints"]["resourceRules"]
    # Only creation: a rollback delete, and the controllers' own updates that
    # undo a fault, must always go through.
    assert all(rule["operations"] == ["CREATE"] for rule in rules)
    guarded = {resource for rule in rules for resource in rule["resources"]}
    gated = {
        kind.lower() + ("" if kind.endswith("Chaos") else "s")
        for folder in ("chaos", "load")
        for path in (KYVERNO_DIR / folder).glob("*.yaml")
        for doc in _docs(path)
        for rule in doc["spec"]["rules"]
        for match in rule["match"]["any"]
        for kind in match["resources"]["kinds"]
    }
    assert guarded == gated, "must cover every kind the Kyverno bundle gates"

    # Anti-drift: the same caps as the engine, the same actions as the composer.
    variables = {v["name"]: v["expression"] for v in spec["variables"]}
    assert int(variables["maxPercent"]) == round(config.max_fault_ratio * 100)
    assert variables["maxDuration"] == f"duration('{config.max_fault_duration_seconds}s')"
    assert int(variables["maxParallelism"]) == config.max_load_parallelism
    assert set(re.findall(r"'([a-z-]+)'", variables["machineActions"])) == set(VM_ACTIONS.values())
    text = " ".join(v["expression"] for v in spec["validations"])
    for field in (
        "chaos-enabled", "spec.mode", "spec.value", "spec.duration", "spec.remoteCluster",
        "spec.address", "selector.namespaces", "selector.physicalMachines", "recoverCmd",
        ".options", "spec.parallelism",
    ):  # fmt: skip
        assert field in text


def test_the_api_server_itself_enforces_the_replica_cap() -> None:
    from chaosagent.execute.kubernetes import EXPERIMENTER_USER

    spec = _native("chaosagent-capacity-guardrails")
    # The agent only: the cluster's own autoscaler makes the same calls.
    (condition,) = spec["matchConditions"]
    assert condition["expression"] == f"request.userInfo.username == '{EXPERIMENTER_USER}'"
    variables = {v["name"]: v["expression"] for v in spec["variables"]}
    cap = load_policy_config().max_replica_pct_change
    assert int(variables["maxPercent"]) == round(cap * 100)
    for field in ("spec.replicas", "spec.minReplicas", "spec.maxReplicas"):
        assert field in variables["changes"]


def test_the_native_guardrails_are_installed_with_the_rest() -> None:
    for script in ("install-cluster.sh", "kind-up.sh"):
        text = (CONFIG_DIR.parent / "scripts" / script).read_text()
        assert "config/policies/native/guardrails.yaml" in text


def test_kyverno_keeps_an_admission_pod_through_node_maintenance() -> None:
    # Kyverno's gates fail closed, so with no admission pod left every fault,
    # and every HPA update in the cluster, is refused until one is back.
    (pdb,) = _docs(CONFIG_DIR / "kyverno" / "admission-pdb.yaml")
    assert (pdb["kind"], pdb["metadata"]["namespace"]) == ("PodDisruptionBudget", "kyverno")
    assert pdb["spec"]["maxUnavailable"] == 1
    labels = pdb["spec"]["selector"]["matchLabels"]
    assert labels["app.kubernetes.io/component"] == "admission-controller"
    installer = (CONFIG_DIR.parent / "scripts" / "install-cluster.sh").read_text()
    assert "config/kyverno/admission-pdb.yaml" in installer
    assert "KYVERNO_REPLICAS=3" in installer


def test_replica_cap_matches_engine_config() -> None:
    # Anti-drift: the Kyverno deny must actually block changes ABOVE the engine's
    # max_replica_pct_change. Assert on the parsed deny condition (operator + value),
    # not a substring — a substring check would survive an operator flip to LessThan.
    cap = load_policy_config().max_replica_pct_change
    docs = _docs(KYVERNO_DIR / "cap-replica-change.yaml")
    policy = next(d for d in docs if d.get("kind") == "ClusterPolicy")
    rule = next(r for r in policy["spec"]["rules"] if r["name"] == "bound-replica-percentage")
    conditions = rule["validate"]["deny"]["conditions"]["any"]
    match = [c for c in conditions if c.get("operator") == "GreaterThan" and c.get("value") == cap]
    assert match, (
        f"cap-replica-change must deny when the ratio is GreaterThan {cap} "
        f"(engine max_replica_pct_change); found conditions: {conditions}"
    )


def test_kyverno_policies_enforce_not_audit() -> None:
    checked = 0
    for path in KYVERNO_DIR.rglob("*.yaml"):
        for doc in _docs(path):
            if doc.get("kind") == "ClusterPolicy":
                checked += 1
                assert doc["spec"].get("validationFailureAction") == "Enforce", (
                    f"{path}: policy must Enforce, not Audit"
                )
    assert checked, "no Kyverno ClusterPolicy found — test would pass vacuously"


def test_hpa_write_grant_ships_with_the_hpa_bounds_gate() -> None:
    # Order matters (the Litmus lesson, applied to capacity): the admission cap
    # on HPA bound changes must exist before the experimenter may write
    # HorizontalPodAutoscalers, or a bound change could exceed the cap.
    gate_path = KYVERNO_DIR / "cap-hpa-bounds.yaml"
    assert gate_path.exists(), "the cap-hpa-bounds policy is missing"
    policy = next(d for d in _docs(gate_path) if d.get("kind") == "ClusterPolicy")
    assert policy["spec"]["validationFailureAction"] == "Enforce"
    names = {rule["name"] for rule in policy["spec"]["rules"]}
    assert {"bound-min-replicas-percentage", "bound-max-replicas-percentage"} <= names
    for rule in policy["spec"]["rules"]:
        kinds = rule["match"]["any"][0]["resources"]["kinds"]
        assert "HorizontalPodAutoscaler" in kinds, f"rule {rule['name']} must match HPAs"
        # Denials carry the engine rule id, so both layers read identically.
        assert "replica-cap" in rule["validate"]["message"]

    roles = [
        doc
        for _, doc in _all_manifests()
        if doc.get("kind") == "Role" and "experimenter" in doc["metadata"]["name"]
    ]
    assert roles, "no experimenter Role found — test would pass vacuously"
    hpa_rules = [
        rule
        for role in roles
        for rule in role.get("rules", [])
        if "autoscaling" in rule.get("apiGroups", [])
    ]
    assert hpa_rules, "experimenter Role lacks the autoscaling grant"
    assert "horizontalpodautoscalers" in hpa_rules[0]["resources"]
    assert {"get", "patch", "update"} <= set(hpa_rules[0]["verbs"])
    assert "delete" not in hpa_rules[0]["verbs"], "the agent bounds HPAs, never deletes them"


def test_hpa_bounds_cap_matches_engine_config() -> None:
    # Anti-drift, same shape as the replica-cap check: both HPA bound rules must
    # deny when the fractional change is GreaterThan the engine's cap.
    cap = load_policy_config().max_replica_pct_change
    docs = _docs(KYVERNO_DIR / "cap-hpa-bounds.yaml")
    policy = next(d for d in docs if d.get("kind") == "ClusterPolicy")
    for rule in policy["spec"]["rules"]:
        conditions = rule["validate"]["deny"]["conditions"]["any"]
        match = [
            c for c in conditions if c.get("operator") == "GreaterThan" and c.get("value") == cap
        ]
        assert match, (
            f"{rule['name']} must deny when the ratio is GreaterThan {cap}; "
            f"found conditions: {conditions}"
        )


@pytest.mark.parametrize("policy_file", ["cap-hpa-bounds.yaml", "cap-replica-change.yaml"])
def test_cap_policies_coerce_every_arithmetic_operand(policy_file: str) -> None:
    # Live on Kyverno 1.13.4 cap-hpa-bounds denied EVERY HPA update: after each
    # evaluated validate rule Kyverno re-adds request.object with whole numbers
    # as int64, which its subtract/divide reject ("invalid operand"), so the
    # policy's second rule always failed. No unit test could see that; pin the
    # fix's shape instead: every request field an arithmetic call reads is
    # wrapped in to_number(to_string(...)) in BOTH cap policies, so dropping the
    # coercion on one operand fails the build rather than the next live patch.
    docs = _docs(KYVERNO_DIR / policy_file)
    policy = next(d for d in docs if d.get("kind") == "ClusterPolicy")
    operand_re = re.compile(r"(?:to_number\(to_string\()?request\.(?:old)?[oO]bject\.spec\.\w+")
    for rule in policy["spec"]["rules"]:
        conditions = rule["validate"]["deny"].get("conditions")
        if not conditions:
            continue  # e.g. deny-unbounded-scale-from-zero: preconditions only
        for condition in conditions["any"]:
            key = " ".join(str(condition["key"]).split())
            operands = operand_re.findall(key)
            assert operands, f"{rule['name']}: no request fields found in {key!r}"
            for operand in operands:
                assert operand.startswith("to_number(to_string("), (
                    f"{rule['name']}: operand {operand!r} is not coerced in {key!r}"
                )


def test_litmus_write_grant_ships_with_the_litmus_gate() -> None:
    # Order matters (Phase 2): the chaos-enabled=true admission gate for
    # litmuschaos.io must exist before the experimenter may write ChaosEngines,
    # or a Litmus fault could land in a namespace that never opted in.
    gate_path = KYVERNO_DIR / "chaos" / "require-chaos-namespace-litmus.yaml"
    assert gate_path.exists(), "the Litmus namespace-gate policy is missing"
    policy = next(d for d in _docs(gate_path) if d.get("kind") == "ClusterPolicy")
    assert policy["spec"]["validationFailureAction"] == "Enforce"
    kinds = policy["spec"]["rules"][0]["match"]["any"][0]["resources"]["kinds"]
    assert "ChaosEngine" in kinds
    assert "require-chaos-namespace" in policy["spec"]["rules"][0]["validate"]["message"]

    roles = [
        doc
        for _, doc in _all_manifests()
        if doc.get("kind") == "Role" and "experimenter" in doc["metadata"]["name"]
    ]
    assert roles, "no experimenter Role found — test would pass vacuously"
    litmus_rules = [
        rule
        for role in roles
        for rule in role.get("rules", [])
        if "litmuschaos.io" in rule.get("apiGroups", [])
    ]
    assert litmus_rules, "experimenter Role lacks the litmuschaos.io grant"
    assert "chaosengines" in litmus_rules[0]["resources"]
    assert "create" in litmus_rules[0]["verbs"]


_AGENT_CAP_POLICIES = [
    "cap-replica-change.yaml",
    "cap-hpa-bounds.yaml",
    "load/cap-k6-parallelism.yaml",
]


@pytest.mark.parametrize("policy_file", _AGENT_CAP_POLICIES)
def test_caps_bind_only_the_agent_identity(policy_file: str) -> None:
    # Seen live: unscoped, cap-replica-change refused the cluster's own HPA
    # (1 -> 2 replicas is +100%) for as long as a load test kept CPU above
    # target. A cap on the agent must never bind the autoscaler, a human or a
    # deploy pipeline — every rule matches the experimenter ServiceAccount only,
    # which is the identity every chaosagent write impersonates.
    from chaosagent.execute.kubernetes import EXPERIMENTER_USER

    policy = next(d for d in _docs(KYVERNO_DIR / policy_file) if d.get("kind") == "ClusterPolicy")
    # Subject matching needs the request's userInfo, which background scans lack.
    assert policy["spec"]["background"] is False
    for rule in policy["spec"]["rules"]:
        for clause in rule["match"]["any"]:
            subjects = clause.get("subjects")
            assert subjects, f"{policy_file}: rule {rule['name']} binds every identity"
            users = {
                f"system:serviceaccount:{s['namespace']}:{s['name']}"
                for s in subjects
                if s.get("kind") == "ServiceAccount"
            }
            assert users == {EXPERIMENTER_USER}, (
                f"{policy_file}: rule {rule['name']} must bind exactly the identity the "
                f"executors impersonate ({EXPERIMENTER_USER}); found {subjects}"
            )
        assert "exclude" not in rule, f"{policy_file}: scope by subject, not by exclusion"


def test_cap_identity_is_the_one_the_rolebinding_grants() -> None:
    # The same ServiceAccount must be named in three places: the RoleBinding
    # that grants the writes, the policies that cap them, and the executors'
    # impersonation header. A rename in one would silently unbind the caps.
    from chaosagent.execute.kubernetes import EXPERIMENTER_USER

    bound = {
        f"system:serviceaccount:{subject['namespace']}:{subject['name']}"
        for _, doc in _all_manifests()
        if doc.get("kind") == "RoleBinding" and "experimenter" in doc["metadata"]["name"]
        for subject in doc.get("subjects", [])
    }
    assert bound == {EXPERIMENTER_USER}


def test_replica_cap_reads_a_scale_to_zero_as_zero() -> None:
    # A Scale (or Deployment) at 0 replicas omits spec.replicas. Live, the bare
    # path made subtract() fail with "invalid operand" instead of producing a
    # replica-cap denial; the new value must default to 0.
    docs = _docs(KYVERNO_DIR / "cap-replica-change.yaml")
    policy = next(d for d in docs if d.get("kind") == "ClusterPolicy")
    rule = next(r for r in policy["spec"]["rules"] if r["name"] == "bound-replica-percentage")
    key = " ".join(str(rule["validate"]["deny"]["conditions"]["any"][0]["key"]).split())
    assert "to_number(to_string(request.object.spec.replicas || `0`))" in key
    assert "request.object.spec.replicas || `0`" in " ".join(rule["validate"]["message"].split())


def test_k6_parallelism_cap_matches_engine_config() -> None:
    # Anti-drift: the admission twin of `load-cap` must deny above the engine's
    # max_load_parallelism, and say so with the engine's rule id.
    cap = load_policy_config().max_load_parallelism
    policy = next(
        d
        for d in _docs(KYVERNO_DIR / "load" / "cap-k6-parallelism.yaml")
        if d.get("kind") == "ClusterPolicy"
    )
    (rule,) = policy["spec"]["rules"]
    assert "TestRun" in rule["match"]["any"][0]["resources"]["kinds"]
    conditions = rule["validate"]["deny"]["conditions"]["any"]
    match = [c for c in conditions if c.get("operator") == "GreaterThan" and c.get("value") == cap]
    assert match, f"cap-k6-parallelism must deny GreaterThan {cap}; found {conditions}"
    message = " ".join(rule["validate"]["message"].split())
    assert "[load-cap]" in message and f"cap of {cap} runner pods" in message


def test_spec_parallelism_bound_matches_engine_config() -> None:
    # The same number is the upper bound on LoadTestSpec.parallelism, so a spec
    # the engine would refuse for parallelism never validates in the first place.
    from chaosagent.loadtest import LoadTestSpec

    bound = next(
        meta.le
        for meta in LoadTestSpec.model_fields["parallelism"].metadata
        if hasattr(meta, "le")
    )
    assert bound == load_policy_config().max_load_parallelism


def test_k6_write_grant_ships_with_its_gates() -> None:
    # Gate before grant: the experimenter may create TestRuns only under the
    # namespace gate and the parallelism cap.
    load_dir = KYVERNO_DIR / "load"
    for gate in ("require-chaos-namespace-k6.yaml", "cap-k6-parallelism.yaml"):
        policy = next(d for d in _docs(load_dir / gate) if d.get("kind") == "ClusterPolicy")
        assert policy["spec"]["validationFailureAction"] == "Enforce"
        assert "TestRun" in policy["spec"]["rules"][0]["match"]["any"][0]["resources"]["kinds"]
    roles = [
        doc
        for _, doc in _all_manifests()
        if doc.get("kind") == "Role" and "experimenter" in doc["metadata"]["name"]
    ]
    assert roles, "no experimenter Role found — test would pass vacuously"
    k6_rules = [
        rule for role in roles for rule in role.get("rules", []) if "k6.io" in rule["apiGroups"]
    ]
    assert k6_rules and "create" in k6_rules[0]["verbs"]


def test_the_agent_cannot_write_configmaps() -> None:
    # The k6 script lives in a ConfigMap an operator installs; if the agent
    # could write ConfigMaps it could swap the script it is about to run.
    for path, doc in _all_manifests():
        if doc.get("kind") not in ("Role", "ClusterRole"):
            continue
        for rule in doc.get("rules", []):
            if "configmaps" not in rule.get("resources", []):
                continue
            verbs = {verb.lower() for verb in rule.get("verbs", [])}
            assert verbs <= {"get", "list", "watch"}, f"{path}: ConfigMap write grant {verbs}"


def test_scenario_configmap_matches_the_packaged_script() -> None:
    # The lifecycle refuses to run a script that differs from the one it ships,
    # so the checked-in manifest must be byte-identical to the packaged file.
    from chaosagent.loadtest import SCENARIO_CONFIGMAP, SCENARIO_FILE, scenario_script

    (doc,) = _docs(CONFIG_DIR / "load" / "k6-scenario-configmap.yaml")
    assert doc["kind"] == "ConfigMap"
    assert doc["metadata"]["name"] == SCENARIO_CONFIGMAP
    assert doc["data"] == {SCENARIO_FILE: scenario_script()}, (
        "config/load/k6-scenario-configmap.yaml is stale; regenerate it with "
        "`chaosagent loadtest-script --namespace boutique`"
    )


# -- the in-cluster agent's own identity ---------------------------------------------


def test_impersonation_is_pinned_to_the_experimenter_serviceaccount() -> None:
    # The pod runs read-only and acts as the experimenter by impersonation. That
    # right must name exactly one ServiceAccount: an open `impersonate` (any
    # ServiceAccount, or users/groups) would be cluster-admin by another route.
    grants = []
    for path, doc in _all_manifests():
        if doc.get("kind") not in ("Role", "ClusterRole"):
            continue
        for rule in doc.get("rules", []):
            if "impersonate" in rule.get("verbs", []) or "*" in rule.get("verbs", []):
                grants.append((path, doc, rule))
    assert len(grants) == 1, "exactly one impersonation grant is expected"
    path, role, rule = grants[0]
    assert role["kind"] == "Role", f"{path}: impersonation must be namespaced"
    assert role["metadata"]["namespace"] == "chaos-agent-system"
    assert rule == {
        "apiGroups": [""],
        "resources": ["serviceaccounts"],
        "resourceNames": ["agent-experimenter"],
        "verbs": ["impersonate"],
    }


def test_only_the_agent_pod_identity_may_impersonate() -> None:
    docs = _docs(RBAC_DIR / "03-agent-runtime.yaml")
    binding = next(doc for doc in docs if doc["kind"] == "RoleBinding")
    assert binding["roleRef"] == {
        "apiGroup": "rbac.authorization.k8s.io",
        "kind": "Role",
        "name": "chaos-agent-runtime",
    }
    assert binding["subjects"] == [
        {"kind": "ServiceAccount", "name": "agent-observer", "namespace": "chaos-agent-system"}
    ]
