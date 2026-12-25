"""Per-rule coverage of the deterministic policy engine."""

from __future__ import annotations

from chaosagent.domain.actions import FaultSpec, LoadShape, ProposedAction, ReplicaChange
from chaosagent.domain.enums import ActionType, EnvironmentTier, FaultType, TargetKind
from chaosagent.domain.policy import PolicyConfig
from chaosagent.policy import PolicyEngine


def _fault(duration: int = 60, ratio: float = 0.3) -> FaultSpec:
    return FaultSpec(
        fault_type=FaultType.POD_KILL,
        selector={"app": "payments"},
        ratio=ratio,
        duration_seconds=duration,
    )


def _inject(**overrides: object) -> ProposedAction:
    base: dict[str, object] = dict(
        action_type=ActionType.INJECT_FAULT,
        target_id="cluster-a",
        environment=EnvironmentTier.DEV,
        namespace="payments",
        namespace_chaos_enabled=True,
        fault=_fault(),
        ttl_seconds=300,
        concurrent_experiments=0,
        incident_active=False,
    )
    base.update(overrides)
    return ProposedAction(**base)  # type: ignore[arg-type]


def _rules(action: ProposedAction, config: PolicyConfig | None = None) -> set[str]:
    decision = PolicyEngine(config=config).evaluate(action)
    return {v.rule for v in decision.violations}


def test_valid_inject_is_allowed() -> None:
    assert PolicyEngine().evaluate(_inject()).allowed is True


def test_observe_is_always_allowed_even_on_prod() -> None:
    action = ProposedAction(
        action_type=ActionType.OBSERVE,
        target_id="cluster-a",
        environment=EnvironmentTier.PROD,
    )
    assert PolicyEngine().evaluate(action).allowed is True


def test_env_scope_blocks_prod_state_change() -> None:
    assert "env-scope" in _rules(_inject(environment=EnvironmentTier.PROD))


def test_require_chaos_namespace() -> None:
    assert "require-chaos-namespace" in _rules(_inject(namespace_chaos_enabled=False))


def test_require_namespace_scope() -> None:
    assert "require-namespace-scope" in _rules(_inject(namespace=None))


def test_replica_cap_blocks_large_change() -> None:
    action = ProposedAction(
        action_type=ActionType.SCALE_WORKLOAD,
        target_id="cluster-a",
        environment=EnvironmentTier.DEV,
        namespace="payments",
        replica_change=ReplicaChange(current=2, desired=6),  # +200%
    )
    assert "replica-cap" in _rules(action)


def test_replica_cap_allows_within_bound() -> None:
    action = ProposedAction(
        action_type=ActionType.SCALE_WORKLOAD,
        target_id="cluster-a",
        environment=EnvironmentTier.DEV,
        namespace="payments",
        replica_change=ReplicaChange(current=4, desired=6),  # +50% == cap
    )
    assert PolicyEngine().evaluate(action).allowed is True


def test_fault_duration_cap() -> None:
    assert "fault-duration-cap" in _rules(_inject(fault=_fault(duration=1200)))


def test_fault_blast_radius_cap() -> None:
    assert "fault-blast-radius" in _rules(_inject(fault=_fault(ratio=0.9)))


def test_require_ttl_missing() -> None:
    assert "require-ttl" in _rules(_inject(ttl_seconds=None))


def test_require_ttl_over_ceiling() -> None:
    assert "require-ttl" in _rules(_inject(ttl_seconds=99999))


def test_single_experiment() -> None:
    assert "single-experiment" in _rules(_inject(concurrent_experiments=1))


def test_incident_freeze() -> None:
    assert "incident-freeze" in _rules(_inject(incident_active=True))


def test_all_violations_reported_together() -> None:
    # A maximally-bad action should surface every relevant rule, not just the first.
    rules = _rules(
        _inject(
            environment=EnvironmentTier.PROD,
            namespace_chaos_enabled=False,
            fault=_fault(duration=5000, ratio=0.99),
            ttl_seconds=None,
            concurrent_experiments=3,
            incident_active=True,
        )
    )
    assert {
        "env-scope",
        "require-chaos-namespace",
        "fault-duration-cap",
        "fault-blast-radius",
        "require-ttl",
        "single-experiment",
        "incident-freeze",
    } <= rules


def test_config_is_respected() -> None:
    loose = PolicyConfig(max_fault_ratio=1.0, max_fault_duration_seconds=10000)
    action = _inject(fault=_fault(duration=5000, ratio=0.99))
    assert PolicyEngine(config=loose).evaluate(action).allowed


def test_apply_load_requires_chaos_namespace() -> None:
    # Load is also disruptive; the namespace opt-in must gate it too.
    action = ProposedAction(
        action_type=ActionType.APPLY_LOAD,
        target_id="cluster-a",
        environment=EnvironmentTier.DEV,
        namespace="payments",
        namespace_chaos_enabled=False,
        ttl_seconds=300,
    )
    assert "require-chaos-namespace" in _rules(action)


def test_incident_freeze_covers_capacity_actions() -> None:
    # A scale during a firing incident could compound the outage — freeze it.
    action = ProposedAction(
        action_type=ActionType.SCALE_WORKLOAD,
        target_id="cluster-a",
        environment=EnvironmentTier.DEV,
        namespace="payments",
        replica_change=ReplicaChange(current=4, desired=5),
        incident_active=True,
    )
    assert "incident-freeze" in _rules(action)


def _capacity(current: int, desired: int) -> ProposedAction:
    return ProposedAction(
        action_type=ActionType.SCALE_WORKLOAD,
        target_id="cluster-a",
        environment=EnvironmentTier.DEV,
        namespace="payments",
        replica_change=ReplicaChange(current=current, desired=desired),
    )


def test_revert_admissible_allows_a_downscale_whose_revert_fits_the_cap() -> None:
    # 4->3 is -25%; its revert (3->4) is +33% — both inside the 0.5 cap.
    assert PolicyEngine().evaluate(_capacity(4, 3)).allowed is True


def test_revert_admissible_denies_a_downscale_with_an_inadmissible_revert() -> None:
    # 4->2 is -50% (inside the cap), but its revert (2->4) would be +100%.
    rules = _rules(_capacity(4, 2))
    assert "replica-cap" not in rules
    assert "revert-admissible" in rules


def test_upscales_within_cap_are_always_revertible() -> None:
    # An in-cap upscale's inverse is a smaller fractional change, so the rule
    # can never deny an upscale the replica cap admits.
    for current in range(1, 30):
        desired = current + (current // 2)  # the largest in-cap upscale
        assert PolicyEngine().evaluate(_capacity(current, desired)).allowed is True


def test_revert_admissible_is_deterministic() -> None:
    engine = PolicyEngine()
    first = engine.evaluate(_capacity(4, 2))
    for _ in range(20):
        assert engine.evaluate(_capacity(4, 2)) == first


def test_namespace_scope_denies_out_of_scope() -> None:
    action = _inject(
        namespace="boutique",
        target_allowed_namespaces=("payments",),
    )
    assert "namespace-scope" in _rules(action)


def test_namespace_scope_allows_in_scope() -> None:
    action = _inject(
        namespace="payments",
        target_allowed_namespaces=("payments", "boutique"),
    )
    assert PolicyEngine().evaluate(action).allowed is True


def test_non_namespaced_target_is_exempt_from_namespace_scope() -> None:
    # A cloud-account right-size has no namespace and must not be denied for lacking one.
    action = ProposedAction(
        action_type=ActionType.RIGHT_SIZE,
        target_id="cloud-acct",
        environment=EnvironmentTier.DEV,
        target_kind=TargetKind.CLOUD_ACCOUNT,
        namespace=None,
        replica_change=ReplicaChange(current=4, desired=5),
    )
    assert PolicyEngine().evaluate(action).allowed is True


def test_vm_group_actions_are_namespaced() -> None:
    # A VM group's machines are PhysicalMachine objects in one namespace: a VM
    # fault must name it, and the namespace gates apply exactly as for pods.
    unscoped = _inject(namespace=None, target_kind=TargetKind.VM_GROUP)
    assert "require-namespace-scope" in _rules(unscoped)
    outside = _inject(
        namespace="vms", target_kind=TargetKind.VM_GROUP, target_allowed_namespaces=("other",)
    )
    assert "namespace-scope" in _rules(outside)
    unlabelled = _inject(
        namespace="vms", target_kind=TargetKind.VM_GROUP, namespace_chaos_enabled=False
    )
    assert "require-chaos-namespace" in _rules(unlabelled)


def _load(**overrides: object) -> ProposedAction:
    base: dict[str, object] = dict(
        action_type=ActionType.APPLY_LOAD,
        target_id="cluster-a",
        environment=EnvironmentTier.DEV,
        namespace="payments",
        namespace_chaos_enabled=True,
        load=LoadShape(peak_users=200, duration_seconds=600, parallelism=2),
        ttl_seconds=900,
        concurrent_experiments=0,
        incident_active=False,
    )
    base.update(overrides)
    return ProposedAction(**base)  # type: ignore[arg-type]


def test_a_load_test_within_the_caps_is_allowed() -> None:
    assert PolicyEngine().evaluate(_load()).allowed is True


def test_load_cap_denies_too_many_users() -> None:
    action = _load(load=LoadShape(peak_users=2001, duration_seconds=600))
    decision = PolicyEngine().evaluate(action)
    assert {v.rule for v in decision.violations} == {"load-cap"}
    assert "2001 users, over the cap of 2000" in decision.reason()


def test_load_cap_denies_too_long_a_test() -> None:
    action = _load(load=LoadShape(peak_users=10, duration_seconds=1801), ttl_seconds=2000)
    assert _rules(action) == {"load-cap"}


def test_load_cap_denies_too_many_generator_pods() -> None:
    action = _load(load=LoadShape(peak_users=10, duration_seconds=60, parallelism=11))
    assert _rules(action) == {"load-cap"}


def test_load_cap_allows_exactly_the_caps() -> None:
    config = PolicyConfig()
    shape = LoadShape(
        peak_users=config.max_load_users,
        duration_seconds=config.max_load_duration_seconds,
        parallelism=config.max_load_parallelism,
    )
    assert PolicyEngine().evaluate(_load(load=shape, ttl_seconds=3600)).allowed is True


def test_load_cap_reports_every_exceeded_dimension() -> None:
    action = _load(load=LoadShape(peak_users=5000, duration_seconds=4000, parallelism=50))
    violations = [v for v in PolicyEngine().evaluate(action).violations if v.rule == "load-cap"]
    assert len(violations) == 3


def test_load_cap_follows_the_configured_caps() -> None:
    config = PolicyConfig(max_load_users=50)
    assert _rules(_load(), config) == {"load-cap"}


def test_a_load_action_without_a_declared_shape_is_refused() -> None:
    # Fail closed: load that cannot be judged is not waved through.
    decision = PolicyEngine().evaluate(_load(load=None))
    assert {v.rule for v in decision.violations} == {"load-cap"}
    assert "must declare its load shape" in decision.reason()


def test_load_cap_ignores_other_action_types() -> None:
    assert "load-cap" not in _rules(_inject())


def test_load_tests_are_frozen_on_prod_like_every_state_change() -> None:
    assert "env-scope" in _rules(_load(environment=EnvironmentTier.PROD))


def test_load_tests_obey_the_namespace_ttl_concurrency_and_incident_rules() -> None:
    assert "require-chaos-namespace" in _rules(_load(namespace_chaos_enabled=False))
    assert "require-ttl" in _rules(_load(ttl_seconds=None))
    assert "single-experiment" in _rules(_load(concurrent_experiments=1))
    assert "incident-freeze" in _rules(_load(incident_active=True))
