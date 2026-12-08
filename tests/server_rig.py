"""Shared rig for the in-cluster agent suites: a scripted RunBackend and the
small helpers for testing a worker thread without sleeping on a guess."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from chaosagent.clock import Clock
from chaosagent.server import (
    RunJournal,
    RunKind,
    RunOutcome,
    RunQueue,
    RunRecord,
    ValidatedSpec,
)

TOKEN = "s3cret-token"


def spec(title: str = "probe", **fields: Any) -> dict[str, Any]:
    return {"title": title, "namespace": "boutique", **fields}


class FakeBackend:
    """A RunBackend whose behaviour is read from the spec itself:

    ``{"behaviour": "block"}``  runs until :attr:`release` is set (or aborted)
    ``{"behaviour": "raise"}``  raises ``RuntimeError("boom")``
    ``{"exit_code": N}``        finishes with that exit code (default 0)
    ``{"teardown_error": "…"}`` an interrupted run notes that its teardown
                                failed, as the real lifecycles do
    """

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.executed: list[str] = []
        #: Titles whose run was interrupted and tore down on the way out.
        self.torn_down: list[str] = []
        self.dry_runs: list[bool] = []

    def validate(self, kind: RunKind, spec: dict[str, Any]) -> ValidatedSpec:
        if "title" not in spec:
            raise ValueError(f"invalid {kind.value} spec: title: Field required")
        return ValidatedSpec(
            kind=kind,
            title=str(spec["title"]),
            namespace=str(spec.get("namespace", "")),
            model=spec,
            document=dict(spec),
        )

    def execute(self, spec: ValidatedSpec, *, dry_run: bool, clock: Clock) -> RunOutcome:
        self.executed.append(spec.title)
        self.dry_runs.append(dry_run)
        self.started.set()
        behaviour = spec.model.get("behaviour")
        try:
            if behaviour == "raise":
                raise RuntimeError("boom")
            while behaviour == "block" and not self.release.is_set():
                clock.sleep(0.005)
        except BaseException as exc:
            self.torn_down.append(spec.title)
            if spec.model.get("teardown_error"):
                exc.add_note(str(spec.model["teardown_error"]))
            raise
        return RunOutcome(
            exit_code=int(spec.model.get("exit_code", 0)),
            state="done",
            summary=f"ran {spec.title}",
            report={"title": spec.title},
            text=f"report for {spec.title}",
        )


def wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    """Poll until ``predicate`` holds; fail the test if it never does."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition was not reached in time")
        time.sleep(0.002)


def finished(queue: RunQueue, run_id: str) -> RunRecord:
    """Block until the run is terminal and return its record."""
    wait_until(lambda: queue.get(run_id).status.is_terminal)
    return queue.get(run_id)


def make_queue(
    tmp_path: Path, backend: FakeBackend | None = None, **kwargs: Any
) -> tuple[RunQueue, FakeBackend]:
    backend = backend or FakeBackend()
    return RunQueue(backend, RunJournal(tmp_path / "runs"), **kwargs), backend
