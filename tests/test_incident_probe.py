"""The incident-freeze probe shared by the experiment and capacity runners."""

from __future__ import annotations

import pytest

from chaosagent.observe import firing_alerts_query, make_incident_probe
from fakes import ScriptedPrometheus

QUERY = firing_alerts_query("boutique")


def test_query_is_bound_to_the_namespace_and_to_firing_alerts() -> None:
    assert 'namespace="boutique"' in QUERY
    assert 'alertstate="firing"' in QUERY
    assert QUERY.startswith("count(")


def test_query_ignores_the_kube_prometheus_meta_alerts() -> None:
    # Watchdog is the always-on heartbeat; InfoInhibitor fires for a namespace
    # as soon as an info alert is merely pending there. Neither is an incident.
    assert 'alertname!~"Watchdog|InfoInhibitor"' in QUERY


def test_query_ignores_info_severity_but_keeps_unlabelled_alerts() -> None:
    # A negative regex match: severity="info" is excluded, an absent severity
    # label (empty string) is NOT — unknown alerts freeze the run (fail closed).
    assert 'severity!~"info"' in QUERY
    assert 'severity="' not in QUERY


@pytest.mark.parametrize(
    ("scripted", "expected"),
    [(None, False), (0.0, False), (1.0, True), (3.0, True)],
)
def test_probe_reports_an_incident_only_when_alerts_are_counted(
    scripted: float | None, expected: bool
) -> None:
    probe = make_incident_probe(ScriptedPrometheus({QUERY: [scripted]}))
    assert probe("boutique") is expected


def test_probe_propagates_metric_errors_so_preflight_fails_closed() -> None:
    probe = make_incident_probe(ScriptedPrometheus({QUERY: [RuntimeError("prom down")]}))
    with pytest.raises(RuntimeError):
        probe("boutique")
