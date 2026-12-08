"""The experiment lifecycle when the fault never happens, the delete sticks,
or the run is interrupted — each one a finding from the live kind rig."""

from __future__ import annotations

from typing import Any

import pytest

from chaosagent.analyze import build_report, render_text
from chaosagent.execute import AppliedExperiment, InjectionStatus
from chaosagent.experiment import (
    ExperimentState,
    run_lifecycle,
)
from fakes import FakeClock, FakeExecutor, ScriptedPrometheus
from lifecycle_rig import LOAD as _LOAD
from lifecycle_rig import QUERY as _QUERY
from lifecycle_rig import experiment_deps as _deps
from lifecycle_rig import experiment_spec as _spec

# -- "admitted" is not "took effect" ---------------------------------------------
#
# Each of these was a live finding on the kind rig: the run was scored 100/100
# and exited 0 while nothing had actually happened to the workload.


def _injection(by_kind: dict[str, InjectionStatus]) -> Any:
    def probe(applied: AppliedExperiment) -> InjectionStatus:
        return by_kind.get(applied.kind, InjectionStatus(injected=True))

    return probe


def test_a_fault_that_never_injected_is_not_scored_as_resilience() -> None:
    journal: list[str] = []
    clock = FakeClock(journal=journal)
    executor = FakeExecutor(journal, clock=clock)
    deps = _deps(ScriptedPrometheus({_QUERY: [3.0]}), clock=clock, executor=executor)
    deps.injection_status = _injection(
        {"PodChaos": InjectionStatus(injected=False, detail="unable to set tcs")}
    )

    run = run_lifecycle(_spec(), deps)

    assert run.state is ExperimentState.FAILED
    assert run.failed_from is ExperimentState.ROLLBACK
    assert "the fault was admitted but never took effect" in (run.failure_reason or "")
    assert "unable to set tcs" in (run.failure_reason or "")
    assert "says nothing about resilience" in (run.failure_reason or "")
    assert not run.aborted
    # It is still torn down, and the write slot released.
    assert executor.deleted and deps.gate.active_binding() is None
    # No recovery window is sat out for a fault that never happened.
    assert not run.recovery_results


def test_load_that_never_started_fails_the_run() -> None:
    clock = FakeClock()
    executor = FakeExecutor(clock=clock)
    deps = _deps(ScriptedPrometheus({_QUERY: [3.0]}), clock=clock, executor=executor)
    deps.injection_status = _injection(
        {
            "TestRun": InjectionStatus(
                injected=False,
                detail="k6 never started generating load (stage: initialization)",
            )
        }
    )

    run = run_lifecycle(_spec(load=_LOAD), deps)

    assert run.state is ExperimentState.FAILED
    assert "the load was admitted but never took effect" in (run.failure_reason or "")
    assert "stage: initialization" in (run.failure_reason or "")
    assert {applied.kind for applied in executor.deleted} == {"PodChaos", "TestRun"}


def test_injection_is_read_before_the_rollback_delete() -> None:
    # The engine's status goes with the CR: ask first, delete second.
    journal: list[str] = []
    clock = FakeClock(journal=journal)
    executor = FakeExecutor(journal, clock=clock)
    deps = _deps(ScriptedPrometheus({_QUERY: [3.0]}), clock=clock, executor=executor)

    def probe(applied: AppliedExperiment) -> InjectionStatus:
        journal.append("injection_status")
        return InjectionStatus(injected=True)

    deps.injection_status = probe

    run = run_lifecycle(_spec(), deps)

    assert run.state is ExperimentState.DONE
    assert journal.index("injection_status") < journal.index("delete")


def test_an_injected_fault_is_scored_as_before() -> None:
    deps = _deps(ScriptedPrometheus({_QUERY: [3.0]}))
    deps.injection_status = _injection({})
    run = run_lifecycle(_spec(), deps)
    assert run.state is ExperimentState.DONE and run.recovery_results


def test_an_engine_that_cannot_say_is_not_a_verdict() -> None:
    # Unknown (None) and an unanswerable probe both leave the run as it was.
    for probe in (
        _injection({"PodChaos": InjectionStatus(injected=None)}),
        lambda applied: (_ for _ in ()).throw(RuntimeError("api timeout")),
    ):
        deps = _deps(ScriptedPrometheus({_QUERY: [3.0]}))
        deps.injection_status = probe
        assert run_lifecycle(_spec(), deps).state is ExperimentState.DONE


def test_an_abort_is_never_downgraded_by_the_injection_probe() -> None:
    # A breach aborts on the same tick whatever the engine later says.
    deps = _deps(ScriptedPrometheus({_QUERY: [3.0, 3.0, 3.0, 0.0]}))
    deps.injection_status = _injection({"PodChaos": InjectionStatus(injected=False)})
    run = run_lifecycle(_spec(), deps)
    assert run.aborted and run.state is ExperimentState.DONE


def test_a_delete_stuck_on_a_finalizer_is_reported() -> None:
    # Live: a NetworkChaos stayed Terminating and then refused the next run via
    # single-experiment, with nothing in this run's report to explain it.
    deps = _deps(ScriptedPrometheus({_QUERY: [3.0]}))
    deps.still_exists = lambda applied: True

    run = run_lifecycle(_spec(), deps)

    assert run.state is ExperimentState.DONE
    assert "still exists after its delete was accepted" in (run.rollback_error or "")
    assert "will block later experiments in 'boutique'" in (run.rollback_error or "")


def test_a_never_injected_run_waits_for_finalizers_before_calling_a_delete_stuck() -> None:
    # Live: the NetworkChaos was reported stuck and was gone four seconds
    # later. With no recovery window to wait through, the check must poll.
    clock = FakeClock()
    deps = _deps(ScriptedPrometheus({_QUERY: [3.0]}), clock=clock)
    deps.injection_status = _injection({"PodChaos": InjectionStatus(injected=False)})
    answers = iter([True, True, False])
    deps.still_exists = lambda applied: next(answers)

    run = run_lifecycle(_spec(), deps)

    assert run.state is ExperimentState.FAILED
    assert run.rollback_error is None


def test_a_never_injected_run_reports_a_delete_that_stays_stuck() -> None:
    clock = FakeClock()
    deps = _deps(ScriptedPrometheus({_QUERY: [3.0]}), clock=clock)
    deps.injection_status = _injection({"PodChaos": InjectionStatus(injected=False)})
    deps.still_exists = lambda applied: True
    before = clock.now()

    run = run_lifecycle(_spec(), deps)

    assert "still exists after its delete was accepted" in (run.rollback_error or "")
    # Bounded: the grace is not an open-ended wait.
    assert clock.now() - before < 600


def test_a_never_injected_run_is_reported_as_not_measured() -> None:
    # Live: such a run printed "resilience : 60.0/100 ... NOT recovered" and
    # suggested investigating recovery — for a fault that never happened.
    deps = _deps(ScriptedPrometheus({_QUERY: [3.0]}))
    deps.injection_status = _injection(
        {"PodChaos": InjectionStatus(injected=False, detail="unable to set tcs")}
    )

    report = build_report(run_lifecycle(_spec(), deps))
    text = render_text(report)

    assert report.inconclusive and report.resilience_score == 0.0
    assert report.suggestions == ()
    assert "resilience : not measured (nothing was injected)" in text
    assert "NOT recovered" not in text and "-> not scored" in text


def test_a_completed_run_is_not_inconclusive() -> None:
    report = build_report(run_lifecycle(_spec(), _deps(ScriptedPrometheus({_QUERY: [3.0]}))))
    assert not report.inconclusive and report.resilience_score == 100.0


def test_a_completed_delete_leaves_no_note() -> None:
    deps = _deps(ScriptedPrometheus({_QUERY: [3.0]}))
    deps.still_exists = lambda applied: False
    assert run_lifecycle(_spec(), deps).rollback_error is None


def test_an_unconfirmable_delete_is_recorded_not_raised() -> None:
    deps = _deps(ScriptedPrometheus({_QUERY: [3.0]}))
    deps.still_exists = lambda applied: (_ for _ in ()).throw(RuntimeError("api timeout"))
    run = run_lifecycle(_spec(), deps)
    assert run.state is ExperimentState.DONE
    assert "could not confirm" in (run.rollback_error or "")


def test_the_k6_image_override_reaches_the_load_testrun() -> None:
    executor = FakeExecutor()
    deps = _deps(ScriptedPrometheus({_QUERY: [3.0]}), executor=executor)
    deps.k6_image = "mirror.local/k6:2.4.0"

    run_lifecycle(_spec(load=_LOAD), deps)

    testrun = next(cr for cr in executor.dry_runs if cr["kind"] == "TestRun")
    assert testrun["spec"]["runner"] == {"image": "mirror.local/k6:2.4.0"}


# -- an interrupt with a fault live ----------------------------------------------


class _InterruptingPrometheus:
    """Answers the baseline, then raises KeyboardInterrupt mid-observation."""

    def __init__(self, healthy_reads: int) -> None:
        self._left = healthy_reads

    def scalar(self, query: str) -> float | None:
        if self._left <= 0:
            raise KeyboardInterrupt
        self._left -= 1
        return 3.0


def test_ctrl_c_with_a_fault_live_tears_it_down_before_propagating() -> None:
    clock = FakeClock()
    executor = FakeExecutor(clock=clock)
    # Baseline takes three readings (t=0,5,10); the interrupt lands in OBSERVE.
    deps = _deps(_InterruptingPrometheus(4), clock=clock, executor=executor)  # type: ignore[arg-type]

    with pytest.raises(KeyboardInterrupt):
        run_lifecycle(_spec(load=_LOAD), deps)

    assert {applied.kind for applied in executor.applied} == {"PodChaos", "TestRun"}
    assert {applied.kind for applied in executor.deleted} == {"PodChaos", "TestRun"}
    assert deps.gate.active_binding() is None


def test_ctrl_c_before_injection_only_releases_the_write_slot() -> None:
    executor = FakeExecutor()
    deps = _deps(_InterruptingPrometheus(1), executor=executor)  # type: ignore[arg-type]

    with pytest.raises(KeyboardInterrupt):
        run_lifecycle(_spec(), deps)

    assert not executor.applied and not executor.deleted
    assert deps.gate.active_binding() is None
