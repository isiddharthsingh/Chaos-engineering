"""The agent's run queue — one worker, a journal on disk, and a way to stop.

The in-cluster agent accepts runs over HTTP and executes them one at a time
(the permission gate is single-slot and ``single-experiment`` allows one per
namespace anyway). Everything about *how* a run executes lives behind
:class:`RunBackend`; this module only sequences, records and aborts.

Three properties matter here:

  * A submitted spec is validated before it is queued, so a bad request is a
    400 now rather than a failed run later.
  * An abort reaches a run that is mid-sleep: the run's clock raises
    :class:`RunAborted`, which is a ``BaseException`` so no ``except Exception``
    on the way up can swallow it, and every lifecycle tears down what it
    applied before letting it through.
  * Records survive a restart. Runs a previous process left queued or running
    are marked interrupted (their resources are swept by the caller), never
    silently resumed.
  * A record never claims a cleanup that did not happen: an abort whose
    teardown failed, and an interrupted run whose leftovers could not be
    swept, say so.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from collections import deque
from collections.abc import Collection
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from chaosagent.clock import Clock

log = logging.getLogger("chaosagent.server")

#: Most runs waiting behind the one in progress. Past it, submissions are
#: refused rather than queued without bound.
MAX_QUEUED = 20
#: Finished records kept on disk; the oldest are pruned past this.
MAX_RECORDS = 200


class RunKind(StrEnum):
    EXPERIMENT = "experiment"
    LOADTEST = "loadtest"
    CAPACITY = "capacity"


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    #: The lifecycle ran to a result (see ``exit_code`` for which).
    FINISHED = "finished"
    #: An operator stopped it; whatever it had applied was torn down.
    ABORTED = "aborted"
    #: The agent restarted while it was queued or running.
    INTERRUPTED = "interrupted"
    #: The lifecycle raised — a bug or an unreachable dependency, not a verdict.
    ERROR = "error"

    @property
    def is_terminal(self) -> bool:
        return self not in (RunStatus.QUEUED, RunStatus.RUNNING)


class RunAborted(BaseException):
    """Raised inside a run by its clock when an operator aborts it."""


class QueueFullError(RuntimeError):
    """The queue is at :data:`MAX_QUEUED`; the submission was not accepted."""


class RunStoreError(RuntimeError):
    """The run could not be written to the journal; it was not accepted."""


class RunNotFoundError(KeyError):
    """No run with that id."""


class RunRecord(BaseModel):
    """One submitted run, from acceptance to its report."""

    model_config = ConfigDict(extra="forbid")

    id: str
    kind: RunKind
    title: str
    namespace: str
    dry_run: bool = False
    status: RunStatus = RunStatus.QUEUED
    submitted_at: float
    started_at: float | None = None
    finished_at: float | None = None
    #: The CLI exit-code contract: 0 ok, 2 denied, 3 auto-aborted, 1 error.
    exit_code: int | None = None
    #: The lifecycle's own terminal state (``done`` / ``failed``).
    state: str | None = None
    #: One line: the capacity answer, the verdict, or why it did not run.
    summary: str | None = None
    error: str | None = None
    spec: dict[str, Any] = Field(default_factory=dict)
    report: dict[str, Any] | None = None
    #: The report as the CLI would print it.
    text: str | None = None

    def brief(self) -> dict[str, Any]:
        """The record without its spec and report — for listings."""
        return self.model_dump(mode="json", exclude={"spec", "report", "text"})


@dataclass(frozen=True)
class RunOutcome:
    """What a backend hands back for one executed run."""

    exit_code: int
    state: str
    summary: str
    report: dict[str, Any]
    text: str


@dataclass(frozen=True)
class ValidatedSpec:
    """A spec the backend has parsed and is willing to run."""

    kind: RunKind
    title: str
    namespace: str
    #: The typed model, opaque to the queue and handed back to ``execute``.
    model: Any
    #: The canonical JSON form, as stored on the record.
    document: dict[str, Any]


class RunBackend(Protocol):
    """How runs are validated and executed (live, or a fake in tests)."""

    def validate(self, kind: RunKind, spec: dict[str, Any]) -> ValidatedSpec:
        """Parse ``spec``; raise ``ValueError`` with a readable reason if it
        is not acceptable to this agent."""
        ...

    def execute(self, spec: ValidatedSpec, *, dry_run: bool, clock: Clock) -> RunOutcome:
        """Run it to completion on the worker thread, using ``clock`` for every
        sleep so an abort can interrupt it."""
        ...


class AbortableClock:
    """Wall clock whose ``sleep`` ends early — by raising — once aborted."""

    def __init__(self) -> None:
        self._aborted = threading.Event()

    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        if self._aborted.wait(max(0.0, seconds)):
            raise RunAborted

    def abort(self) -> None:
        self._aborted.set()

    @property
    def aborted(self) -> bool:
        return self._aborted.is_set()


class RunJournal:
    """Run records as one JSON file each, written atomically."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._directory.mkdir(parents=True, exist_ok=True)

    def save(self, record: RunRecord) -> None:
        path = self._directory / f"{record.id}.json"
        scratch = path.with_suffix(".json.tmp")
        scratch.write_text(record.model_dump_json())
        os.replace(scratch, path)

    def load_all(self) -> list[RunRecord]:
        records: list[RunRecord] = []
        for path in sorted(self._directory.glob("*.json")):
            try:
                records.append(RunRecord.model_validate_json(path.read_text()))
            except (OSError, ValueError):
                # A truncated or foreign file must not stop the agent starting.
                continue
        return sorted(records, key=lambda record: record.submitted_at)

    def delete(self, run_id: str) -> None:
        (self._directory / f"{run_id}.json").unlink(missing_ok=True)


def _interrupted_reason(record: RunRecord, unswept: Collection[str]) -> str:
    """What a restart did to a run the previous process left unfinished — and,
    as exactly as this process can know it, what became of what it applied."""
    if not record.started_at:
        return "the agent restarted before this run started; it had applied nothing"
    restarted = "the agent restarted while this run was in progress"
    if record.dry_run:
        return f"{restarted}; a dry run applies nothing"
    if record.kind is RunKind.CAPACITY:
        # A replica count carries no owner label, so the startup sweep cannot
        # find it — and the previous count died with the old process.
        return (
            f"{restarted}; a replica change is NOT undone at startup: if it had been "
            "applied, the workload is still at the spec's desired count — check it "
            "and set it back if the change was not wanted"
        )
    if record.namespace in unswept:
        return (
            f"{restarted}; the startup sweep of namespace {record.namespace!r} failed, "
            "so what it had applied may still be there (see the agent's log)"
        )
    return f"{restarted}; anything it had applied was removed at startup"


@dataclass
class _Pending:
    record: RunRecord
    spec: ValidatedSpec
    clock: AbortableClock = field(default_factory=AbortableClock)


class RunQueue:
    """Accepts runs, executes them one at a time, and remembers the results."""

    def __init__(
        self,
        backend: RunBackend,
        journal: RunJournal,
        *,
        max_queued: int = MAX_QUEUED,
        max_records: int = MAX_RECORDS,
        unswept: Collection[str] = (),
    ) -> None:
        """``unswept`` names the namespaces whose startup sweep failed, so a
        run interrupted there is not recorded as cleaned up."""
        self._backend = backend
        self._journal = journal
        self._max_queued = max_queued
        self._max_records = max_records
        self._lock = threading.Lock()
        self._wake = threading.Condition(self._lock)
        self._records: dict[str, RunRecord] = {}
        self._pending: deque[_Pending] = deque()
        self._current: _Pending | None = None
        self._stopping = False
        self._worker: threading.Thread | None = None
        for record in journal.load_all():
            if not record.status.is_terminal:
                record.status = RunStatus.INTERRUPTED
                record.finished_at = time.time()
                record.exit_code = 1
                record.error = _interrupted_reason(record, unswept)
                self._persist(record)
            self._records[record.id] = record

    # -- lifecycle of the worker -------------------------------------------------

    def start(self) -> None:
        with self._lock:
            if self._worker is not None:
                return
            self._worker = threading.Thread(target=self._work, name="chaosagent-run", daemon=True)
            self._worker.start()

    def stop(self, *, timeout: float = 30.0) -> None:
        """Abort the run in progress, drop what is queued, and wait for the
        worker — the SIGTERM path, so nothing is left applied on shutdown."""
        with self._wake:
            self._stopping = True
            for pending in self._pending:
                self._finish_unstarted(pending.record, "the agent shut down before it started")
            self._pending.clear()
            if self._current is not None:
                self._current.clock.abort()
            self._wake.notify_all()
            worker = self._worker
        if worker is not None:
            worker.join(timeout)

    @property
    def alive(self) -> bool:
        worker = self._worker
        return worker is not None and worker.is_alive()

    # -- the API the HTTP layer uses ---------------------------------------------

    def submit(self, kind: RunKind, spec: dict[str, Any], *, dry_run: bool = False) -> RunRecord:
        """Validate and enqueue. Raises ``ValueError`` (bad spec) or
        :class:`QueueFullError`."""
        validated = self._backend.validate(kind, spec)
        record = RunRecord(
            id=secrets.token_hex(6),
            kind=kind,
            title=validated.title,
            namespace=validated.namespace,
            dry_run=dry_run,
            submitted_at=time.time(),
            spec=validated.document,
        )
        with self._wake:
            if self._stopping:
                raise QueueFullError("the agent is shutting down")
            if len(self._pending) >= self._max_queued:
                raise QueueFullError(
                    f"{len(self._pending)} runs are already queued (limit {self._max_queued})"
                )
            try:
                # Before it is registered: a run that cannot be recorded is
                # refused, not left queued with nothing on disk.
                self._journal.save(record)
            except OSError as exc:
                raise RunStoreError(f"the agent could not record the run: {exc}") from exc
            self._records[record.id] = record
            self._pending.append(_Pending(record=record, spec=validated))
            self._wake.notify_all()
            log.info(
                "run %s accepted: %s %r in %s%s",
                record.id,
                kind.value,
                record.title,
                record.namespace or "-",
                " (dry run)" if dry_run else "",
            )
            return record.model_copy(deep=True)

    def get(self, run_id: str) -> RunRecord:
        with self._lock:
            try:
                return self._records[run_id].model_copy(deep=True)
            except KeyError as exc:
                raise RunNotFoundError(run_id) from exc

    def list(self, *, limit: int = 50) -> list[RunRecord]:
        """Most recent first."""
        with self._lock:
            records = sorted(
                self._records.values(), key=lambda record: record.submitted_at, reverse=True
            )
            return [record.model_copy(deep=True) for record in records[: max(0, limit)]]

    def abort(self, run_id: str) -> RunRecord:
        """Stop a queued or running run. Idempotent for a run already finished:
        its record is returned unchanged."""
        with self._wake:
            record = self._records.get(run_id)
            if record is None:
                raise RunNotFoundError(run_id)
            if self._current is not None and self._current.record.id == run_id:
                # The worker records the outcome once teardown has finished.
                log.warning("run %s: abort requested; tearing down", run_id)
                self._current.clock.abort()
            else:
                for pending in list(self._pending):
                    if pending.record.id == run_id:
                        self._pending.remove(pending)
                        self._finish_unstarted(record, "aborted before it started")
            return record.model_copy(deep=True)

    def counts(self) -> dict[str, int]:
        with self._lock:
            return {
                "queued": len(self._pending),
                "running": 1 if self._current is not None else 0,
                "total": len(self._records),
            }

    # -- internals ---------------------------------------------------------------

    def _persist(self, record: RunRecord) -> None:
        """Write an accepted run's record. A full or read-only data directory
        must not take the worker down with a run in flight: the record stays
        in memory and the failure is logged."""
        try:
            self._journal.save(record)
        except OSError as exc:
            log.error("run %s: could not write its record to the journal: %s", record.id, exc)

    def _finish_unstarted(self, record: RunRecord, reason: str) -> None:
        record.status = RunStatus.ABORTED
        record.finished_at = time.time()
        record.exit_code = 1
        record.error = reason
        self._persist(record)

    def _prune(self) -> None:
        finished = sorted(
            (record for record in self._records.values() if record.status.is_terminal),
            key=lambda record: record.submitted_at,
        )
        for record in finished[: max(0, len(self._records) - self._max_records)]:
            del self._records[record.id]
            try:
                self._journal.delete(record.id)
            except OSError as exc:
                log.error("run %s: could not prune its record: %s", record.id, exc)

    def _work(self) -> None:
        while True:
            with self._wake:
                while not self._pending and not self._stopping:
                    self._wake.wait()
                if self._stopping:
                    return
                pending = self._pending.popleft()
                self._current = pending
                record = pending.record
                record.status = RunStatus.RUNNING
                record.started_at = time.time()
                self._persist(record)
            log.info("run %s started", record.id)
            outcome: RunOutcome | None = None
            status = RunStatus.FINISHED
            error: str | None = None
            try:
                outcome = self._backend.execute(
                    pending.spec, dry_run=record.dry_run, clock=pending.clock
                )
            except RunAborted as exc:
                status = RunStatus.ABORTED
                by = "the agent shutting down" if self._stopping else "an operator"
                # Each lifecycle tears down on the way out and notes on the
                # exception whatever it could not confirm.
                unconfirmed = "; ".join(getattr(exc, "__notes__", ()))
                error = (
                    f"aborted by {by}, but its teardown was not confirmed: {unconfirmed}"
                    if unconfirmed
                    else f"aborted by {by}; everything it had applied was removed"
                )
            except Exception as exc:  # noqa: BLE001 — one bad run must not kill the worker
                status = RunStatus.ERROR
                error = f"{type(exc).__name__}: {exc}"
            with self._wake:
                record.status = status
                record.finished_at = time.time()
                record.error = error
                if outcome is not None:
                    record.exit_code = outcome.exit_code
                    record.state = outcome.state
                    record.summary = outcome.summary
                    record.report = outcome.report
                    record.text = outcome.text
                else:
                    record.exit_code = 1
                self._current = None
                self._persist(record)
                self._prune()
            log.info(
                "run %s %s (exit %s): %s",
                record.id,
                status.value,
                record.exit_code,
                record.summary or error or "",
            )


def parse_kind(value: object) -> RunKind:
    """``value`` as a :class:`RunKind`, with a readable error."""
    try:
        return RunKind(str(value))
    except ValueError:
        kinds = ", ".join(kind.value for kind in RunKind)
        raise ValueError(f"unknown run kind {value!r}; expected one of: {kinds}") from None


def dump_json(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode()
