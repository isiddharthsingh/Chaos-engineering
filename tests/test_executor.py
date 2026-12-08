"""ChaosMeshExecutor: gate-checked apply, ungated delete, Kyverno-carrying denials."""

from __future__ import annotations

import json

import pytest

from chaosagent.agents.permission import ActionBinding, PermissionGate, RunMode
from chaosagent.domain.actions import FaultSpec, ProposedAction
from chaosagent.domain.enums import ActionType, EnvironmentTier, FaultType
from chaosagent.domain.policy import PolicyDecision
from chaosagent.execute import AppliedExperiment, ChaosMeshExecutor, ExecutionDenied
from chaosagent.faults import compose_podchaos
from fakes import FakeApiException, FakeClock, FakeCustomObjectsApi

_FAULT = FaultSpec(
    fault_type=FaultType.POD_KILL,
    selector={"app": "cartservice"},
    ratio=0.34,
    duration_seconds=60,
)


def _action(namespace: str = "boutique") -> ProposedAction:
    return ProposedAction(
        action_type=ActionType.INJECT_FAULT,
        target_id="kind-local",
        environment=EnvironmentTier.DEV,
        namespace=namespace,
        namespace_chaos_enabled=True,
        fault=_FAULT,
        ttl_seconds=300,
    )


def _rig(
    namespace: str = "boutique",
) -> tuple[FakeCustomObjectsApi, ChaosMeshExecutor, ActionBinding]:
    clock = FakeClock(start=1000.0)
    gate = PermissionGate(mode=RunMode.EXPERIMENT, clock=clock)
    binding = gate.bind(_action(namespace), PolicyDecision.allow())
    api = FakeCustomObjectsApi()
    return api, ChaosMeshExecutor(api, gate, clock=clock), binding


def _cr(namespace: str = "boutique", name: str = "probe") -> dict[str, object]:
    return compose_podchaos(_FAULT, namespace=namespace, name=name)


def test_apply_dry_runs_then_creates_and_returns_receipt() -> None:
    api, executor, binding = _rig()
    applied = executor.apply(_cr(), binding)
    assert api.calls == [
        ("create", "boutique", "podchaos", "probe", "All"),  # server-side dry-run first
        ("create", "boutique", "podchaos", "probe", ""),
    ]
    assert applied == AppliedExperiment(
        kind="PodChaos", name="probe", namespace="boutique", applied_at=1000.0
    )


def test_dry_run_alone_never_creates() -> None:
    api, executor, binding = _rig()
    executor.dry_run(_cr(), binding)
    assert api.calls == [("create", "boutique", "podchaos", "probe", "All")]


def test_unbound_gate_denies_before_any_api_call() -> None:
    gate = PermissionGate(mode=RunMode.EXPERIMENT, clock=FakeClock())
    api = FakeCustomObjectsApi()
    executor = ChaosMeshExecutor(api, gate, clock=FakeClock())
    forged = ActionBinding(
        token="forged", action=_action(), decision=PolicyDecision.allow(), expires_at=9e9
    )
    with pytest.raises(ExecutionDenied, match="policy-approved action"):
        executor.apply(_cr(), forged)
    assert api.calls == []


def test_cr_namespace_must_match_the_binding() -> None:
    api, executor, binding = _rig(namespace="boutique")
    with pytest.raises(ExecutionDenied, match="namespace"):
        executor.apply(_cr(namespace="default"), binding)
    assert api.calls == []


def test_unknown_kind_is_refused() -> None:
    api, executor, binding = _rig()
    cr = _cr()
    cr["kind"] = "HTTPChaos"  # a real Chaos Mesh kind we deliberately don't map
    with pytest.raises(ExecutionDenied, match="HTTPChaos"):
        executor.apply(cr, binding)
    assert api.calls == []


def test_admission_denial_surfaces_the_kyverno_rule() -> None:
    api, executor, binding = _rig()
    api.create_error = FakeApiException(
        400,
        body=json.dumps(
            {
                "kind": "Status",
                "message": (
                    "admission webhook denied the request: [require-chaos-namespace] "
                    "namespace 'boutique' is not labelled chaos-enabled=true"
                ),
            }
        ),
    )
    with pytest.raises(ExecutionDenied, match="require-chaos-namespace"):
        executor.apply(_cr(), binding)
    # Denied at the dry-run step: the real create was never attempted.
    assert api.calls == [("create", "boutique", "podchaos", "probe", "All")]


def test_unexpected_api_error_is_not_swallowed() -> None:
    api, executor, binding = _rig()
    api.create_error = RuntimeError("connection reset")
    with pytest.raises(RuntimeError, match="connection reset"):
        executor.apply(_cr(), binding)


def test_delete_is_idempotent_and_never_gated() -> None:
    api, executor, binding = _rig()
    applied = executor.apply(_cr(), binding)
    # An expired/absent binding must not block moving toward safety.
    ungated = ChaosMeshExecutor(
        api, PermissionGate(mode=RunMode.EXPERIMENT, clock=FakeClock()), clock=FakeClock()
    )
    ungated.delete(applied)
    ungated.delete(applied)  # second delete: 404 swallowed
    deletes = [call for call in api.calls if call[0] == "delete"]
    assert len(deletes) == 2


def test_count_running_uses_the_managed_by_selector() -> None:
    api, executor, binding = _rig()
    assert executor.count_running("boutique") == 0
    executor.apply(_cr(), binding)
    assert executor.count_running("boutique") == 1
    assert executor.count_running("other") == 0
    list_calls = [call for call in api.calls if call[0] == "list"]
    assert list_calls[0][3] == "app.kubernetes.io/managed-by=chaosagent"


def test_module_imports_without_the_kubernetes_extra() -> None:
    # The module must not import `kubernetes` at import time; presence of the
    # symbols proves the lazy layout (the real proof is the no-extra CI run).
    from chaosagent.execute import build_experimenter_api, read_namespace_chaos_enabled

    assert callable(build_experimenter_api)
    assert callable(read_namespace_chaos_enabled)


def test_testrun_routes_to_the_k6_api_group() -> None:
    from chaosagent.load import LoadSpec, compose_testrun

    api, executor, binding = _rig()
    load = LoadSpec(script_configmap="checkout-load", duration_seconds=60, ttl_seconds=300)
    cr = compose_testrun(load, namespace="boutique", name="load-probe")
    applied = executor.apply(cr, binding)
    assert api.calls[-2:] == [
        ("create", "boutique", "testruns", "load-probe", "All"),
        ("create", "boutique", "testruns", "load-probe", ""),
    ]
    assert api.groups[-2:] == ["k6.io", "k6.io"]
    assert executor.count_running("boutique") == 1  # the TestRun is counted
    executor.delete(applied)
    assert api.calls[-1] == ("delete", "boutique", "testruns", "load-probe")
    assert api.groups[-1] == "k6.io"


def test_count_running_treats_absent_crds_as_zero() -> None:
    # A rig without k6-operator (or Chaos Mesh) must not fail the pre-flight
    # probe closed: an uninstalled CRD means zero such resources exist.
    api, executor, binding = _rig()
    api.absent_plurals.add("testruns")
    executor.apply(_cr(), binding)
    assert executor.count_running("boutique") == 1


def _k6_cr(name: str = "load-probe") -> dict[str, object]:
    from chaosagent.load import LoadSpec, compose_testrun

    load = LoadSpec(script_configmap="checkout-load", duration_seconds=60, ttl_seconds=300)
    return compose_testrun(load, namespace="boutique", name=name)


def test_stage_reads_the_engine_reported_stage() -> None:
    api, executor, binding = _rig()
    applied = executor.apply(_k6_cr(), binding)
    # Freshly created: the operator has not reported a stage yet.
    assert executor.stage(applied) == ""
    api._objects[("boutique", "testruns", "load-probe")]["status"] = {"stage": "started"}
    assert executor.stage(applied) == "started"
    assert api.calls[-1] == ("get", "boutique", "testruns", "load-probe")
    assert api.groups[-1] == "k6.io"


def test_stage_of_a_deleted_resource_is_none_not_an_error() -> None:
    # The lifecycle tells "gone" from "no stage yet": only the first means the
    # load generator can no longer be running.
    _, executor, binding = _rig()
    applied = executor.apply(_k6_cr(), binding)
    executor.delete(applied)
    assert executor.stage(applied) is None


def test_stage_does_not_swallow_other_api_errors() -> None:
    api, executor, binding = _rig()
    applied = executor.apply(_k6_cr(), binding)

    def boom(*args: object) -> dict[str, object]:
        raise FakeApiException(500, reason="etcd timeout")

    api.get_namespaced_custom_object = boom  # type: ignore[method-assign]
    with pytest.raises(FakeApiException):
        executor.stage(applied)


def test_stage_is_never_gated() -> None:
    api, executor, binding = _rig()
    applied = executor.apply(_k6_cr(), binding)
    executor._gate.unbind(binding)
    assert executor.stage(applied) == ""


def test_sweep_removes_every_managed_resource_and_reports_them() -> None:
    # Crash recovery: a restarted agent must be able to clear what an earlier
    # process left behind, without holding any binding.
    api, executor, binding = _rig()
    executor.apply(_cr(name="left-behind"), binding)
    executor.apply(_k6_cr("left-behind-load"), binding)
    executor._gate.unbind(binding)

    assert sorted(executor.sweep("boutique")) == [
        "PodChaos/left-behind",
        "TestRun/left-behind-load",
    ]
    assert executor.count_running("boutique") == 0
    assert executor.sweep("boutique") == []


def test_sweep_only_lists_by_the_managed_by_label() -> None:
    api, executor, _ = _rig()
    executor.sweep("boutique")
    selectors = {call[3] for call in api.calls if call[0] == "list"}
    assert selectors == {"app.kubernetes.io/managed-by=chaosagent"}


def test_sweep_skips_kinds_whose_crd_is_not_installed() -> None:
    api, executor, binding = _rig()
    executor.apply(_cr(name="left-behind"), binding)
    api.absent_plurals.add("testruns")
    assert executor.sweep("boutique") == ["PodChaos/left-behind"]


def _with_status(
    api: FakeCustomObjectsApi, plural: str, name: str, status: dict[str, object]
) -> None:
    api._objects[("boutique", plural, name)]["status"] = status


def _conditions(**by_type: str) -> dict[str, object]:
    return {"conditions": [{"type": kind, "status": value} for kind, value in by_type.items()]}


def test_a_recorded_injection_counts_even_after_the_fault_recovered() -> None:
    # A timed fault flips AllInjected back to False when it recovers; the
    # per-container injectedCount is what survives to be read at the end.
    api, executor, binding = _rig()
    applied = executor.apply(_cr(), binding)
    _with_status(
        api,
        "podchaos",
        "probe",
        {
            "conditions": [
                {"type": "Selected", "status": "True"},
                {"type": "AllInjected", "status": "False"},
                {"type": "AllRecovered", "status": "True"},
            ],
            "experiment": {
                "containerRecords": [
                    {"id": "boutique/cart-1", "phase": "Not Injected", "injectedCount": 1}
                ]
            },
        },
    )
    assert executor.injection_status(applied).injected is True


def test_all_injected_condition_alone_counts() -> None:
    api, executor, binding = _rig()
    applied = executor.apply(_cr(), binding)
    _with_status(api, "podchaos", "probe", _conditions(AllInjected="True"))
    assert executor.injection_status(applied).injected is True


def test_a_failed_injection_carries_the_engines_own_reason() -> None:
    # The shape seen live for a NetworkChaos on a kernel without netem.
    api, executor, binding = _rig()
    applied = executor.apply(_cr(), binding)
    _with_status(
        api,
        "podchaos",
        "probe",
        {
            "conditions": [
                {"type": "Selected", "status": "True"},
                {"type": "AllInjected", "status": "False"},
            ],
            "experiment": {
                "containerRecords": [
                    {
                        "id": "boutique/cart-1",
                        "phase": "Not Injected",
                        "injectedCount": 0,
                        "events": [
                            {"type": "Failed", "message": "first try"},
                            {"type": "Failed", "message": "unable to set tcs"},
                        ],
                    }
                ]
            },
        },
    )
    status = executor.injection_status(applied)
    assert status.injected is False
    assert status.detail == "unable to set tcs"


def test_a_selector_that_matches_nothing_is_not_an_injection() -> None:
    api, executor, binding = _rig()
    applied = executor.apply(_cr(), binding)
    _with_status(api, "podchaos", "probe", _conditions(Selected="False"))
    status = executor.injection_status(applied)
    assert status.injected is False and status.detail == "its selector matched no pod"


def test_a_cr_nobody_reconciled_was_never_injected() -> None:
    # No status at all after the whole window: the chaos engine is not running.
    _, executor, binding = _rig()
    applied = executor.apply(_cr(), binding)
    status = executor.injection_status(applied)
    assert status.injected is False
    assert "is Chaos Mesh running?" in (status.detail or "")


def test_a_cr_deleted_by_something_else_was_cut_short() -> None:
    _, executor, binding = _rig()
    applied = executor.apply(_cr(), binding)
    executor.delete(applied)
    status = executor.injection_status(applied)
    assert status.injected is False and "no longer exists" in (status.detail or "")


@pytest.mark.parametrize("stage", ["started", "finished"])
def test_a_testrun_that_ran_counts_as_load(stage: str) -> None:
    api, executor, binding = _rig()
    applied = executor.apply(_k6_cr(), binding)
    _with_status(api, "testruns", "load-probe", {"stage": stage})
    assert executor.injection_status(applied).injected is True


@pytest.mark.parametrize("stage", ["", "initialization", "initialized", "created", "error"])
def test_a_testrun_that_never_started_is_not_load(stage: str) -> None:
    # Live: the initializer sat in ImagePullBackOff for the whole fault window.
    api, executor, binding = _rig()
    applied = executor.apply(_k6_cr(), binding)
    if stage:
        _with_status(api, "testruns", "load-probe", {"stage": stage})
    status = executor.injection_status(applied)
    assert status.injected is False
    assert f"stage: {stage or 'none reported'}" in (status.detail or "")


def test_exists_tracks_the_resource_not_the_delete_call() -> None:
    api, executor, binding = _rig()
    applied = executor.apply(_cr(), binding)
    assert executor.exists(applied) is True
    executor.delete(applied)
    assert executor.exists(applied) is False


@pytest.mark.parametrize("stage", ["finished", "error", "stopped"])
def test_an_ended_testrun_is_not_a_running_experiment(stage: str) -> None:
    # A TestRun left behind by an interrupted run generates nothing; it must
    # not refuse every later experiment through single-experiment.
    api, executor, binding = _rig()
    executor.apply(_k6_cr(), binding)
    assert executor.count_running("boutique") == 1
    _with_status(api, "testruns", "load-probe", {"stage": stage})
    assert executor.count_running("boutique") == 0


def test_a_started_testrun_is_a_running_experiment() -> None:
    api, executor, binding = _rig()
    executor.apply(_k6_cr(), binding)
    _with_status(api, "testruns", "load-probe", {"stage": "started"})
    assert executor.count_running("boutique") == 1


def test_runner_exit_codes_are_read_from_the_pods_the_operator_labels() -> None:
    from types import SimpleNamespace

    from chaosagent.execute.kubernetes import runner_exit_codes

    def pod(phase: str, *codes: int | None) -> object:
        statuses = [
            SimpleNamespace(
                state=SimpleNamespace(
                    terminated=None if code is None else SimpleNamespace(exit_code=code)
                )
            )
            for code in codes
        ]
        return SimpleNamespace(status=SimpleNamespace(phase=phase, container_statuses=statuses))

    class Core:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        def list_namespaced_pod(self, namespace: str, *, label_selector: str) -> object:
            self.calls.append((namespace, label_selector))
            return SimpleNamespace(
                items=[
                    pod("Running", None),
                    pod("Failed", 99),  # k6 stopped on a threshold
                    pod("Succeeded", 0),
                    pod("Failed", 0, 137),  # a sidecar exited cleanly, k6 was killed
                    pod("Failed"),  # evicted: no container status to read
                    pod("Pending"),
                ]
            )

    core = Core()
    applied = AppliedExperiment(
        kind="TestRun", name="chaosagent-loadtest-abc", namespace="shop", applied_at=0.0
    )

    assert runner_exit_codes(core, applied) == (99, 0, 137, None)
    assert core.calls == [("shop", "k6_cr=chaosagent-loadtest-abc,runner=true")]
