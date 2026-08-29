"""The incident-freeze probe — "is an alert firing for this namespace?".

One query shared by the experiment and capacity runners, so the two probes
cannot drift. It feeds the engine's ``incident-freeze`` rule.

Two kube-prometheus meta-alerts are excluded by name: ``Watchdog`` is the
always-on heartbeat, and ``InfoInhibitor`` is the routing helper that fires
for a namespace whenever an info-severity alert is merely *pending* there.
Alerts explicitly labelled ``severity="info"`` (e.g. ``CPUThrottlingHigh``,
chronic on any workload with CPU limits) are informational by definition and
do not freeze a run. Anything else that is firing — including an alert with no
severity label at all — does; that is the fail-closed side of the line.
"""

from __future__ import annotations

from collections.abc import Callable

from chaosagent.observe.hypothesis import ScalarSource

#: Alerts that describe the monitoring stack itself, never the namespace.
META_ALERTS: tuple[str, ...] = ("Watchdog", "InfoInhibitor")

#: Severities that never constitute an incident (label absent still counts).
INFORMATIONAL_SEVERITIES: tuple[str, ...] = ("info",)


def firing_alerts_query(namespace: str) -> str:
    """PromQL counting the alerts firing for ``namespace`` that matter."""
    names = "|".join(META_ALERTS)
    severities = "|".join(INFORMATIONAL_SEVERITIES)
    return (
        f'count(ALERTS{{namespace="{namespace}",alertstate="firing",'
        f'alertname!~"{names}",severity!~"{severities}"}})'
    )


def make_incident_probe(metrics: ScalarSource) -> Callable[[str], bool]:
    """Build the ``incident_active`` callable the lifecycles accept.

    An empty result (``None``) is "nothing firing", not "no data": ``count()``
    over an empty vector is empty by PromQL's definition. A transport or query
    error propagates so PREFLIGHT fails closed.
    """

    def incident_active(namespace: str) -> bool:
        firing = metrics.scalar(firing_alerts_query(namespace))
        return firing is not None and firing > 0

    return incident_active
