"""The load-test lifecycle when things go wrong: the generator never starts,
the metrics go blind, teardown cannot be confirmed, or the run is interrupted."""

from __future__ import annotations

import pytest

from chaosagent.loadtest import (
    LoadTestRun,
    LoadTestState,
    StopReason,
    run_loadtest_lifecycle,
)
from chaosagent.observe import PrometheusError
from fakes import FakeLoadExecutor, Journal
from loadtest_rig import LoadMetrics
from loadtest_rig import load_rig as _rig
from loadtest_rig import load_spec as _spec

S = LoadTestState


def _states(run: LoadTestRun) -> list[LoadTestState]:
    return [transition.state for transition in run.transitions]

# -- the load generator never starts -------------------------------------------


def test_a_failed_initializer_fails_fast_and_cleans_up() -> None:
    # Seen live: the initializer job failed two seconds in. The run must not
    # sit out its whole start timeout, and must not leave the TestRun behind.
    executor = FakeLoadExecutor(stages=["", "initialization", "error"])
    deps, _, clock, gate = _rig(executor=executor)

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.state is S.FAILED and run.failed_from is S.START
    assert "ended in stage 'error' before generating any load" in (run.failure_reason or "")
    assert "-initializer" in (run.failure_reason or "")
    assert executor.deleted and gate.active_binding() is None
    assert run.started_at is None and not run.samples
    assert clock.now() < 30


def test_a_generator_that_never_starts_times_out() -> None:
    executor = FakeLoadExecutor(stages=["", "initialization"])
    deps, _, _, gate = _rig(executor=executor)

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.state is S.FAILED
    assert "did not start within 30s (last stage: initialization)" in (run.failure_reason or "")
    assert executor.deleted and gate.active_binding() is None


def test_a_testrun_that_vanishes_before_starting_fails() -> None:
    executor = FakeLoadExecutor(stages=["", None])
    deps, _, _, _ = _rig(executor=executor)

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.state is S.FAILED
    assert "disappeared before generating any load" in (run.failure_reason or "")


def test_an_unreadable_stage_at_start_tears_down() -> None:
    executor = FakeLoadExecutor(stages=[RuntimeError("api timeout")])
    deps, _, _, gate = _rig(executor=executor)

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.state is S.FAILED
    assert "could not watch the load generator start" in (run.failure_reason or "")
    assert executor.deleted and gate.active_binding() is None


def test_a_refused_apply_releases_the_write_slot() -> None:
    executor = FakeLoadExecutor(deny_apply="admission webhook denied")
    deps, _, _, gate = _rig(executor=executor)

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.state is S.FAILED and "load apply failed" in (run.failure_reason or "")
    assert gate.active_binding() is None


def test_load_only_counts_from_the_moment_k6_reports_started() -> None:
    executor = FakeLoadExecutor(stages=["", "initialization", "created", "started"])
    deps, _, _, _ = _rig(executor=executor)

    run = run_loadtest_lifecycle(_spec(), deps)

    # Three 2s polls before "started"; the first sample is at elapsed 0.
    assert run.started_at == 6.0
    assert run.samples[0].elapsed == 0.0


# -- going blind, and teardown that cannot be confirmed ------------------------


def test_losing_the_slo_reading_with_load_running_tears_down() -> None:
    metrics = LoadMetrics(p95_seconds={0: [0.1, PrometheusError("connection refused")]})
    deps, executor, _, gate = _rig(metrics=metrics)

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.state is S.FAILED and run.failed_from is S.RAMP
    assert "observation failed with load running; deleted TestRun" in (run.failure_reason or "")
    assert executor.deleted and gate.active_binding() is None


def test_a_failing_context_reading_never_stops_a_test() -> None:
    metrics = LoadMetrics(cpu=[PrometheusError("timeout")])
    deps, _, _, _ = _rig(metrics=metrics)

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.stop_reason is StopReason.COMPLETED
    assert all(sample.cpu_utilization is None for sample in run.samples)


def test_a_failed_delete_is_recorded_not_raised() -> None:
    executor = FakeLoadExecutor(fail_delete="api server unreachable")
    deps, _, _, gate = _rig(executor=executor)

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.state is S.DONE
    assert "delete of" in (run.rollback_error or "")
    assert "api server unreachable" in (run.rollback_error or "")
    # The write slot is released even when the delete could not be confirmed.
    assert gate.active_binding() is None


def test_losing_the_recovery_readings_keeps_the_result() -> None:
    # Preflight + 13 ticks read fine; the read after the recovery window fails.
    replicas: list[int | Exception] = [1] * 14 + [RuntimeError("api timeout")]
    deps, _, _, _ = _rig(replicas=replicas)

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.state is S.DONE and run.stop_reason is StopReason.COMPLETED
    assert "recovery sampling failed" in (run.rollback_error or "")
    assert run.final_replicas is None


def test_the_recovery_window_is_waited_out_even_without_hypotheses() -> None:
    journal: Journal = []
    deps, _, _, _ = _rig(journal=journal)

    run_loadtest_lifecycle(_spec(recovery_seconds=10), deps)

    assert journal[-1] == "sleep:10"


# -- an interrupt with load running ------------------------------------------------


def test_ctrl_c_mid_ramp_deletes_the_load_before_propagating() -> None:
    # Without this an interrupted run leaves k6 generating load to the end of
    # its profile with nothing watching it.
    replicas: list[int | Exception] = [1, 1, 1, KeyboardInterrupt()]  # type: ignore[list-item]
    deps, executor, _, gate = _rig(replicas=replicas)

    with pytest.raises(KeyboardInterrupt):
        run_loadtest_lifecycle(_spec(), deps)

    assert [applied.kind for applied in executor.applied] == ["TestRun"]
    assert executor.deleted == executor.applied
    assert gate.active_binding() is None


def test_ctrl_c_while_waiting_for_k6_to_start_deletes_the_testrun() -> None:
    executor = FakeLoadExecutor(stages=["", KeyboardInterrupt()])  # type: ignore[list-item]
    deps, _, _, gate = _rig(executor=executor)

    with pytest.raises(KeyboardInterrupt):
        run_loadtest_lifecycle(_spec(), deps)

    assert executor.deleted == executor.applied and executor.applied
    assert gate.active_binding() is None


# -- the load generator itself fails mid-test -------------------------------------


def test_a_testrun_deleted_from_outside_fails_the_run_instead_of_reading_as_a_limit() -> None:
    executor = FakeLoadExecutor(stages=["started"] * 3 + [None])
    deps, _, _, gate = _rig(executor=executor)

    run = run_loadtest_lifecycle(_spec(), deps)

    assert run.stop_reason is StopReason.ENGINE_STOPPED
    assert "was deleted" in (run.stop_detail or "")
    # Somebody removing the load is not the workload giving way.
    assert run.state is S.FAILED
    assert "something other than this run deleted the TestRun" in (run.failure_reason or "")
    assert "no capacity figure" in (run.failure_reason or "")
    assert gate.active_binding() is None


@pytest.mark.parametrize(
    ("code", "said"),
    [
        (137, "killed (exit code 137, usually out of memory"),
        (107, "failed with exit code 107"),
        (None, "exit code could not be read"),
        (0, "ended on its own, without an error, before the profile did"),
    ],
)
def test_a_runner_that_crashed_fails_the_run_instead_of_reading_as_a_limit(
    code: int | None, said: str
) -> None:
    # Only exit code 99 is k6 stopping on its thresholds. A runner the kernel
    # killed at 10 users says nothing about what the workload can hold.
    deps, executor, _, gate = _rig(runner_exits=[(), (), (), (code,)])

    run = run_loadtest_lifecycle(_spec(parallelism=2), deps)

    assert run.state is S.FAILED and S.ABORT not in _states(run)
    assert said in (run.failure_reason or "")
    assert "not the workload reaching a limit" in (run.failure_reason or "")
    assert executor.deleted and gate.active_binding() is None


def test_a_runner_that_crashes_as_the_profile_ends_still_fails_the_run() -> None:
    # A clean exit in the last seconds is the normal finish; a crash is not.
    deps, _, _, _ = _rig(runner_exits=[()] * 11 + [(0, 137)])

    run = run_loadtest_lifecycle(_spec(parallelism=2), deps)

    assert run.state is S.FAILED and "exit code 137" in (run.failure_reason or "")


def test_a_threshold_exit_as_the_profile_ends_leaves_the_verdict_to_the_readings() -> None:
    deps, _, _, _ = _rig(runner_exits=[()] * 11 + [(99, 0)])

    run = run_loadtest_lifecycle(_spec(parallelism=2), deps)

    assert run.stop_reason is StopReason.COMPLETED
