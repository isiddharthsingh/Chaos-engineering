"""The agent's backend: submitted specs run through the unchanged lifecycles."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from chaosagent.clock import SystemClock
from chaosagent.domain.policy import PolicyConfig
from chaosagent.observe import PrometheusClient
from chaosagent.server import (
    AgentBackend,
    AgentConfig,
    LiveDepsFactory,
    RunJournal,
    RunKind,
    RunOutcome,
    RunQueue,
    RunStatus,
)
from fakes import FakeLoadExecutor, ScriptedPrometheus
from loadtest_rig import LoadMetrics
from server_rig import (
    AGENT_TARGET,
    CAPACITY_QUERY,
    EXPERIMENT_QUERY,
    capacity_document,
    experiment_document,
    finished,
    loadtest_document,
    make_backend,
)


def _run(
    backend: AgentBackend, kind: RunKind, document: dict[str, Any], *, dry_run: bool = False
) -> RunOutcome:
    return backend.execute(backend.validate(kind, document), dry_run=dry_run, clock=SystemClock())


# -- validation ------------------------------------------------------------------


def test_a_spec_may_leave_the_target_out_the_agent_serves_one() -> None:
    backend, _ = make_backend()
    validated = backend.validate(RunKind.EXPERIMENT, experiment_document())
    assert validated.model.target_id == "kind-local"
    assert validated.title == "cartservice survives a one-third pod kill"
    assert validated.namespace == "boutique"
    # The stored document is the canonical form, defaults included.
    assert validated.document["target_id"] == "kind-local"


def test_a_spec_naming_this_agents_target_is_accepted() -> None:
    backend, _ = make_backend()
    backend.validate(RunKind.CAPACITY, capacity_document(target_id="kind-local"))


def test_a_spec_for_another_target_is_refused() -> None:
    backend, _ = make_backend()
    with pytest.raises(ValueError, match="targets 'prod-eks' but this agent serves 'kind-local'"):
        backend.validate(RunKind.LOADTEST, loadtest_document() | {"target_id": "prod-eks"})


def test_an_invalid_spec_says_which_field_is_wrong() -> None:
    backend, _ = make_backend()
    document = experiment_document()
    del document["fault"]
    document["ttl_seconds"] = 0
    with pytest.raises(ValueError) as error:
        backend.validate(RunKind.EXPERIMENT, document)
    message = str(error.value)
    assert message.startswith("invalid experiment spec: ")
    assert "fault: Field required" in message and "ttl_seconds:" in message


def test_a_spec_of_the_wrong_kind_is_refused() -> None:
    backend, _ = make_backend()
    with pytest.raises(ValueError, match="invalid capacity spec"):
        backend.validate(RunKind.CAPACITY, experiment_document())


def test_a_non_object_spec_is_refused() -> None:
    backend, _ = make_backend()
    with pytest.raises(ValueError, match="must be a JSON object"):
        backend.validate(RunKind.EXPERIMENT, ["not", "an", "object"])  # type: ignore[arg-type]


# -- the three lifecycles ---------------------------------------------------------


def test_a_load_test_answers_the_capacity_question() -> None:
    backend, factory = make_backend()
    outcome = _run(backend, RunKind.LOADTEST, loadtest_document())

    assert outcome.exit_code == 0 and outcome.state == "done"
    assert "20 users" in outcome.summary
    assert outcome.text.startswith("load test  : how many shoppers can the frontend hold")
    assert outcome.report["answer"] == outcome.summary
    assert factory.load_executor.applied and factory.write_slot_free


def test_a_load_test_that_breaks_the_slo_reports_the_breaking_point() -> None:
    # 10 users are fine; 20 push p95 to 900 ms against a 500 ms SLO.
    backend, factory = make_backend(
        load_metrics=LoadMetrics(p95_seconds={0: [0.1], 1: [0.9]}, error_rate={0: [0.0], 1: [0.0]})
    )
    outcome = _run(backend, RunKind.LOADTEST, loadtest_document())

    assert outcome.exit_code == 3
    assert "broke" in outcome.summary
    assert factory.load_executor.deleted and factory.write_slot_free


def test_an_experiment_is_scored() -> None:
    backend, factory = make_backend()
    outcome = _run(backend, RunKind.EXPERIMENT, experiment_document())

    assert outcome.exit_code == 0 and outcome.state == "done"
    assert outcome.summary == "steady state held; resilience 100.0/100"
    assert outcome.report["resilience_score"] == 100.0
    assert "experiment : cartservice survives" in outcome.text
    assert factory.executor.applied and factory.executor.deleted and factory.write_slot_free


def test_an_experiment_that_breaches_is_auto_aborted() -> None:
    backend, factory = make_backend(
        experiment_metrics=ScriptedPrometheus({EXPERIMENT_QUERY: [3.0, 3.0, 3.0, 0.0]})
    )
    outcome = _run(backend, RunKind.EXPERIMENT, experiment_document())

    assert outcome.exit_code == 3
    assert outcome.summary.startswith("auto-aborted: steady-state hypothesis 'replicas' breached")
    assert factory.executor.deleted


def test_a_policy_denial_is_a_recorded_result_not_an_error() -> None:
    # Scope is the engine's verdict: the run is accepted, denied, and says why.
    backend, factory = make_backend()
    outcome = _run(backend, RunKind.EXPERIMENT, experiment_document(namespace="kube-system"))

    assert outcome.exit_code == 2 and outcome.state == "failed"
    assert outcome.summary.startswith("policy pre-flight denied:")
    assert factory.executor.applied == []


def test_a_capacity_change_that_holds_is_kept() -> None:
    backend, factory = make_backend()
    outcome = _run(backend, RunKind.CAPACITY, capacity_document())

    assert outcome.exit_code == 0
    assert outcome.summary == "deployment/cartservice: 4 -> 3 replicas, change kept"
    assert factory.scale_api.current == 3 and factory.write_slot_free


def test_a_capacity_change_that_breaches_is_reverted() -> None:
    backend, factory = make_backend(
        capacity_metrics=ScriptedPrometheus({CAPACITY_QUERY: [100.0, 100.0, 100.0, 900.0]})
    )
    outcome = _run(backend, RunKind.CAPACITY, capacity_document())

    assert outcome.exit_code == 3
    assert outcome.summary.startswith("auto-reverted: steady-state hypothesis 'latency' breached")
    assert factory.scale_api.current == 4


@pytest.mark.parametrize(
    ("kind", "document"),
    [
        (RunKind.EXPERIMENT, experiment_document()),
        (RunKind.LOADTEST, loadtest_document()),
        (RunKind.CAPACITY, capacity_document()),
    ],
)
def test_a_dry_run_applies_nothing(kind: RunKind, document: dict[str, Any]) -> None:
    backend, factory = make_backend()
    outcome = _run(backend, kind, document, dry_run=True)

    assert outcome.exit_code == 0
    assert outcome.summary.startswith("pre-flight passed") and outcome.text == outcome.summary
    assert factory.executor.applied == [] and factory.load_executor.applied == []
    assert factory.scale_api.current == 4 and factory.write_slot_free


def test_the_prometheus_client_is_closed_after_each_run() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        result = [{"metric": {}, "value": [0, "3"]}]
        return httpx.Response(
            200, json={"status": "success", "data": {"resultType": "vector", "result": result}}
        )

    client = PrometheusClient("http://prom", transport=httpx.MockTransport(answer))
    backend, _ = make_backend(experiment_metrics=client)

    assert _run(backend, RunKind.EXPERIMENT, experiment_document()).exit_code == 0
    assert client._http.is_closed  # noqa: SLF001 — the leak this guards is not observable otherwise


# -- through the queue ------------------------------------------------------------


class _AbortOnTick(LoadMetrics):
    """Asks the queue to abort the run once the ramp is under way."""

    def __init__(self) -> None:
        super().__init__()
        self.queue: RunQueue | None = None
        self.run_id = ""

    def scalar(self, query: str) -> float | None:
        if "k6_http_req_duration_p95" in query and self.queue is not None:
            self.queue.abort(self.run_id)
        return super().scalar(query)


def test_aborting_a_load_test_mid_ramp_removes_the_load_and_frees_the_slot(
    tmp_path: Path,
) -> None:
    metrics = _AbortOnTick()
    backend, factory = make_backend(load_metrics=metrics)
    queue = RunQueue(backend, RunJournal(tmp_path / "runs"))
    accepted = queue.submit(RunKind.LOADTEST, loadtest_document())
    metrics.queue, metrics.run_id = queue, accepted.id
    queue.start()
    try:
        record = finished(queue, accepted.id)
    finally:
        queue.stop(timeout=5)

    assert record.status is RunStatus.ABORTED
    assert [applied.kind for applied in factory.load_executor.applied] == ["TestRun"]
    assert [applied.kind for applied in factory.load_executor.deleted][-1] == "TestRun"
    assert factory.write_slot_free


def test_an_abort_whose_delete_fails_is_recorded_as_unconfirmed(tmp_path: Path) -> None:
    # The lifecycle's own record of the failed delete dies with its frame; the
    # run record must still not say the load was removed.
    metrics = _AbortOnTick()
    backend, factory = make_backend(load_metrics=metrics)
    factory.load_executor = FakeLoadExecutor(clock=factory.clock, fail_delete="apiserver 503")
    queue = RunQueue(backend, RunJournal(tmp_path / "runs"))
    accepted = queue.submit(RunKind.LOADTEST, loadtest_document())
    metrics.queue, metrics.run_id = queue, accepted.id
    queue.start()
    try:
        record = finished(queue, accepted.id)
    finally:
        queue.stop(timeout=5)

    assert record.status is RunStatus.ABORTED
    assert "its teardown was not confirmed" in (record.error or "")
    assert "apiserver 503" in (record.error or "")
    assert factory.write_slot_free


def test_a_run_through_the_queue_keeps_its_report(tmp_path: Path) -> None:
    backend, _ = make_backend()
    queue = RunQueue(backend, RunJournal(tmp_path / "runs"))
    queue.start()
    try:
        record = finished(queue, queue.submit(RunKind.EXPERIMENT, experiment_document()).id)
    finally:
        queue.stop(timeout=5)

    assert record.status is RunStatus.FINISHED and record.exit_code == 0
    assert record.spec["target_id"] == "kind-local"
    assert record.report is not None and record.report["resilience_score"] == 100.0


# -- what the agent says about itself ------------------------------------------------


def test_info_describes_scope_and_holds_no_secret() -> None:
    backend, _ = make_backend()
    info = backend.info()
    assert info["target"] == {
        "id": "kind-local",
        "name": "Local kind rig",
        "kind": "kubernetes",
        "environment": "dev",
        "provider": "unknown",
        "namespaces": ["boutique"],
    }
    assert info["machines"] is None
    assert info["kinds"] == ["experiment", "loadtest", "capacity"]
    assert info["k6_metrics_exported"] is True
    # The caps runs here are judged by, so `agent plan` can design inside them.
    assert info["policy"]["max_load_users"] == PolicyConfig().max_load_users
    assert "token" not in str(info).lower()


def test_sweep_is_delegated_per_namespace() -> None:
    backend, factory = make_backend()
    assert backend.sweep("boutique") == ["PodChaos/leftover-in-boutique"]
    assert factory.swept == ["boutique"]


def test_the_factory_defaults_to_the_live_one() -> None:
    backend = AgentBackend(AgentConfig(target=AGENT_TARGET))
    assert isinstance(backend._factory, LiveDepsFactory)  # noqa: SLF001
    assert backend.registry.get("kind-local") == AGENT_TARGET
