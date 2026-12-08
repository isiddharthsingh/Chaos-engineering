"""The agent's run queue: one worker, a journal on disk, and a way to stop."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from chaosagent.server import (
    AbortableClock,
    QueueFullError,
    RunAborted,
    RunJournal,
    RunKind,
    RunNotFoundError,
    RunQueue,
    RunRecord,
    RunStatus,
)
from chaosagent.server.runs import RunStoreError, parse_kind
from server_rig import FakeBackend, finished, make_queue, spec, wait_until


@pytest.fixture
def running(tmp_path: Path) -> Iterator[tuple[RunQueue, FakeBackend]]:
    queue, backend = make_queue(tmp_path)
    queue.start()
    yield queue, backend
    backend.release.set()
    queue.stop(timeout=5)


def test_a_submitted_run_executes_and_keeps_its_report(
    running: tuple[RunQueue, FakeBackend],
) -> None:
    queue, _ = running
    accepted = queue.submit(RunKind.LOADTEST, spec("frontend capacity", exit_code=3))
    assert accepted.status is RunStatus.QUEUED and accepted.namespace == "boutique"

    record = finished(queue, accepted.id)

    assert record.status is RunStatus.FINISHED
    assert record.exit_code == 3 and record.state == "done"
    assert record.summary == "ran frontend capacity"
    assert record.report == {"title": "frontend capacity"}
    assert record.text == "report for frontend capacity"
    assert record.started_at is not None and record.finished_at is not None


def test_a_bad_spec_is_refused_before_anything_is_queued(tmp_path: Path) -> None:
    queue, backend = make_queue(tmp_path)
    with pytest.raises(ValueError, match="title: Field required"):
        queue.submit(RunKind.EXPERIMENT, {"namespace": "boutique"})
    assert queue.list() == [] and backend.executed == []
    assert not list((tmp_path / "runs").iterdir())


def test_runs_execute_one_at_a_time_in_submission_order(
    running: tuple[RunQueue, FakeBackend],
) -> None:
    queue, backend = running
    first = queue.submit(RunKind.EXPERIMENT, spec("first", behaviour="block"))
    second = queue.submit(RunKind.EXPERIMENT, spec("second"))
    assert backend.started.wait(5)

    # The second is not started while the first holds the worker.
    assert queue.get(second.id).status is RunStatus.QUEUED
    assert queue.counts() == {"queued": 1, "running": 1, "total": 2}
    backend.release.set()

    finished(queue, second.id)
    assert backend.executed == ["first", "second"]
    assert queue.get(first.id).status is RunStatus.FINISHED


def test_dry_run_reaches_the_backend(running: tuple[RunQueue, FakeBackend]) -> None:
    queue, backend = running
    record = finished(queue, queue.submit(RunKind.CAPACITY, spec(), dry_run=True).id)
    assert record.dry_run and backend.dry_runs == [True]


def test_aborting_a_running_run_interrupts_its_sleep_and_tears_down(
    running: tuple[RunQueue, FakeBackend],
) -> None:
    queue, backend = running
    accepted = queue.submit(RunKind.LOADTEST, spec("long ramp", behaviour="block"))
    assert backend.started.wait(5)

    queue.abort(accepted.id)
    record = finished(queue, accepted.id)

    assert record.status is RunStatus.ABORTED and record.exit_code == 1
    assert "aborted by an operator" in (record.error or "")
    assert backend.torn_down == ["long ramp"]
    assert record.report is None


def test_an_abort_whose_teardown_failed_does_not_claim_a_clean_removal(
    running: tuple[RunQueue, FakeBackend],
) -> None:
    queue, backend = running
    accepted = queue.submit(
        RunKind.LOADTEST,
        spec("stuck", behaviour="block", teardown_error="delete of 'load-1' failed: 503"),
    )
    assert backend.started.wait(5)

    queue.abort(accepted.id)
    record = finished(queue, accepted.id)

    assert record.status is RunStatus.ABORTED
    assert record.error == (
        "aborted by an operator, but its teardown was not confirmed: "
        "delete of 'load-1' failed: 503"
    )


def test_aborting_a_queued_run_never_starts_it(running: tuple[RunQueue, FakeBackend]) -> None:
    queue, backend = running
    queue.submit(RunKind.EXPERIMENT, spec("holder", behaviour="block"))
    queued = queue.submit(RunKind.EXPERIMENT, spec("never"))
    assert backend.started.wait(5)

    aborted = queue.abort(queued.id)

    assert aborted.status is RunStatus.ABORTED
    assert "before it started" in (aborted.error or "")
    backend.release.set()
    wait_until(lambda: queue.counts()["running"] == 0)
    assert backend.executed == ["holder"]


def test_aborting_a_finished_run_changes_nothing(running: tuple[RunQueue, FakeBackend]) -> None:
    queue, _ = running
    record = finished(queue, queue.submit(RunKind.EXPERIMENT, spec()).id)
    assert queue.abort(record.id) == record


def test_an_unknown_run_is_reported_as_such(tmp_path: Path) -> None:
    queue, _ = make_queue(tmp_path)
    with pytest.raises(RunNotFoundError):
        queue.get("nope")
    with pytest.raises(RunNotFoundError):
        queue.abort("nope")


def test_a_run_that_raises_is_an_error_and_the_worker_survives(
    running: tuple[RunQueue, FakeBackend],
) -> None:
    queue, _ = running
    broken = queue.submit(RunKind.EXPERIMENT, spec("broken", behaviour="raise"))
    after = queue.submit(RunKind.EXPERIMENT, spec("after"))

    assert finished(queue, after.id).status is RunStatus.FINISHED
    record = queue.get(broken.id)
    assert record.status is RunStatus.ERROR and record.exit_code == 1
    assert record.error == "RuntimeError: boom"
    assert queue.alive


def test_the_queue_is_bounded(tmp_path: Path) -> None:
    queue, _ = make_queue(tmp_path, max_queued=2)  # no worker: everything stays queued
    queue.submit(RunKind.EXPERIMENT, spec("a"))
    queue.submit(RunKind.EXPERIMENT, spec("b"))
    with pytest.raises(QueueFullError, match="limit 2"):
        queue.submit(RunKind.EXPERIMENT, spec("c"))
    assert len(queue.list()) == 2


def test_listing_is_newest_first_and_limited(tmp_path: Path) -> None:
    queue, _ = make_queue(tmp_path)
    for title in ("a", "b", "c"):
        queue.submit(RunKind.EXPERIMENT, spec(title))
        time.sleep(0.002)
    assert [record.title for record in queue.list()] == ["c", "b", "a"]
    assert [record.title for record in queue.list(limit=1)] == ["c"]


def test_records_survive_a_restart(tmp_path: Path) -> None:
    queue, backend = make_queue(tmp_path)
    queue.start()
    done = finished(queue, queue.submit(RunKind.LOADTEST, spec("kept")).id)
    queue.stop(timeout=5)

    reloaded = RunQueue(backend, RunJournal(tmp_path / "runs"))

    assert reloaded.get(done.id) == done


def test_a_run_a_previous_process_left_unfinished_is_marked_interrupted(
    tmp_path: Path,
) -> None:
    # A crashed agent: one run was mid-flight, one still queued. Neither is
    # resumed — a half-run test is not a result, and its resources are swept.
    first, _ = make_queue(tmp_path)
    queued = first.submit(RunKind.EXPERIMENT, spec("queued"))
    running = first.submit(RunKind.EXPERIMENT, spec("running"))
    journal = RunJournal(tmp_path / "runs")
    record = first.get(running.id)
    record.status = RunStatus.RUNNING
    record.started_at = 1.0
    journal.save(record)

    restarted, backend = make_queue(tmp_path)
    restarted.start()
    try:
        assert restarted.get(running.id).status is RunStatus.INTERRUPTED
        assert "in progress" in (restarted.get(running.id).error or "")
        assert "removed at startup" in (restarted.get(running.id).error or "")
        assert restarted.get(queued.id).status is RunStatus.INTERRUPTED
        assert "before this run started" in (restarted.get(queued.id).error or "")
        assert restarted.get(queued.id).exit_code == 1
        assert backend.executed == []
        # ...and the verdict is on disk, not only in memory.
        assert journal.load_all()[0].status is RunStatus.INTERRUPTED
    finally:
        restarted.stop(timeout=5)


def test_a_corrupt_record_does_not_stop_the_agent_starting(tmp_path: Path) -> None:
    queue, _ = make_queue(tmp_path)
    kept = queue.submit(RunKind.EXPERIMENT, spec("kept"))
    (tmp_path / "runs" / "garbage.json").write_text("{not json")
    (tmp_path / "runs" / "foreign.json").write_text('{"hello": "world"}')

    reloaded, _ = make_queue(tmp_path)

    assert [record.id for record in reloaded.list()] == [kept.id]


def test_old_finished_records_are_pruned(tmp_path: Path) -> None:
    queue, _ = make_queue(tmp_path, max_records=2)
    queue.start()
    try:
        ids = []
        for title in ("a", "b", "c"):
            ids.append(finished(queue, queue.submit(RunKind.EXPERIMENT, spec(title)).id).id)
            time.sleep(0.002)
        wait_until(lambda: queue.counts()["total"] == 2)
        assert [record.title for record in queue.list()] == ["c", "b"]
        assert not (tmp_path / "runs" / f"{ids[0]}.json").exists()
    finally:
        queue.stop(timeout=5)


def _left_running(tmp_path: Path, kind: RunKind, **fields: object) -> str:
    """Leave a record on disk as a crashed agent would: started, never finished."""
    record = RunRecord(
        id="abc123", kind=kind, title="probe", namespace="boutique", submitted_at=1.0,
        status=RunStatus.RUNNING, started_at=2.0, **fields,  # type: ignore[arg-type]
    )  # fmt: skip
    RunJournal(tmp_path / "runs").save(record)
    return record.id


def test_an_interrupted_run_is_not_called_clean_when_its_namespace_was_not_swept(
    tmp_path: Path,
) -> None:
    run_id = _left_running(tmp_path, RunKind.EXPERIMENT)

    queue, _ = make_queue(tmp_path, unswept=["boutique"])

    error = queue.get(run_id).error or ""
    assert "startup sweep of namespace 'boutique' failed" in error
    assert "may still be there" in error and "was removed" not in error


def test_an_interrupted_capacity_change_is_reported_as_possibly_still_applied(
    tmp_path: Path,
) -> None:
    # A replica count has no owner label: the startup sweep cannot undo it.
    run_id = _left_running(tmp_path, RunKind.CAPACITY)

    queue, _ = make_queue(tmp_path)

    error = queue.get(run_id).error or ""
    assert "NOT undone at startup" in error and "was removed" not in error


def test_an_interrupted_dry_run_had_nothing_to_remove(tmp_path: Path) -> None:
    run_id = _left_running(tmp_path, RunKind.CAPACITY, dry_run=True)

    queue, _ = make_queue(tmp_path)

    assert "a dry run applies nothing" in (queue.get(run_id).error or "")


class _FailingJournal(RunJournal):
    """A data directory that stops accepting writes after ``good`` saves."""

    def __init__(self, directory: Path, *, good: int) -> None:
        super().__init__(directory)
        self._good = good

    def save(self, record: RunRecord) -> None:
        if self._good <= 0:
            raise OSError(28, "No space left on device")
        self._good -= 1
        super().save(record)


def test_a_run_that_cannot_be_recorded_is_refused_not_left_queued(tmp_path: Path) -> None:
    queue = RunQueue(FakeBackend(), _FailingJournal(tmp_path / "runs", good=0))

    with pytest.raises(RunStoreError, match="No space left on device"):
        queue.submit(RunKind.LOADTEST, spec("unrecorded"))

    assert queue.list() == [] and queue.counts()["queued"] == 0


def test_a_full_data_directory_does_not_kill_the_worker(tmp_path: Path) -> None:
    # The submit is recorded; every later write fails. The run must still
    # execute and the worker must still be there for the next one.
    backend = FakeBackend()
    queue = RunQueue(backend, _FailingJournal(tmp_path / "runs", good=1))
    queue.start()
    try:
        record = finished(queue, queue.submit(RunKind.LOADTEST, spec("unsaved")).id)

        assert record.status is RunStatus.FINISHED and record.text == "report for unsaved"
        assert queue.alive
    finally:
        queue.stop(timeout=5)


def test_stopping_aborts_the_run_in_progress_and_drops_the_queue(tmp_path: Path) -> None:
    # SIGTERM: nothing may be left applied when the pod goes away.
    queue, backend = make_queue(tmp_path)
    queue.start()
    current = queue.submit(RunKind.LOADTEST, spec("current", behaviour="block"))
    waiting = queue.submit(RunKind.LOADTEST, spec("waiting"))
    assert backend.started.wait(5)

    queue.stop(timeout=5)

    assert not queue.alive
    assert backend.torn_down == ["current"] and backend.executed == ["current"]
    assert queue.get(current.id).status is RunStatus.ABORTED
    assert "aborted by the agent shutting down" in (queue.get(current.id).error or "")
    assert queue.get(waiting.id).status is RunStatus.ABORTED
    assert "shut down" in (queue.get(waiting.id).error or "")
    with pytest.raises(QueueFullError, match="shutting down"):
        queue.submit(RunKind.LOADTEST, spec("late"))


def test_starting_twice_keeps_one_worker(tmp_path: Path) -> None:
    queue, _ = make_queue(tmp_path)
    queue.start()
    queue.start()
    try:
        workers = [t for t in threading.enumerate() if t.name == "chaosagent-run" and t.is_alive()]
        assert len(workers) == 1
    finally:
        queue.stop(timeout=5)


# -- the clock an abort reaches through -------------------------------------------


def test_the_abortable_clock_sleeps_normally_until_aborted() -> None:
    clock = AbortableClock()
    before = time.monotonic()
    clock.sleep(0.02)
    assert time.monotonic() - before >= 0.015
    assert not clock.aborted and clock.now() > 0


def test_an_abort_wakes_a_sleeping_run_immediately() -> None:
    clock = AbortableClock()
    raised: list[BaseException] = []

    def sleeper() -> None:
        try:
            clock.sleep(60)
        except RunAborted as exc:
            raised.append(exc)

    thread = threading.Thread(target=sleeper)
    thread.start()
    clock.abort()
    thread.join(5)

    assert not thread.is_alive() and len(raised) == 1


def test_an_aborted_clock_refuses_every_later_sleep() -> None:
    # Teardown code that sleeps again must not hang around either.
    clock = AbortableClock()
    clock.abort()
    for _ in range(2):
        with pytest.raises(RunAborted):
            clock.sleep(0)


def test_run_aborted_is_not_an_ordinary_exception() -> None:
    # `except Exception` on the way up (every lifecycle has several) must not
    # be able to swallow an abort.
    assert not issubclass(RunAborted, Exception)


def test_parse_kind_names_the_choices() -> None:
    assert parse_kind("loadtest") is RunKind.LOADTEST
    with pytest.raises(ValueError, match="experiment, loadtest, capacity"):
        parse_kind("stress")
    with pytest.raises(ValueError, match="unknown run kind None"):
        parse_kind(None)
