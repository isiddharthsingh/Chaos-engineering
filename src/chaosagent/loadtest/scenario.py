"""Compose the k6 run for a load test — pure functions, no I/O beyond reading
the packaged script.

The split that keeps this safe:

  * the k6 *script* is fixed and shipped with chaosagent (``scenario.js``). It
    lives in a ConfigMap an operator installs once per chaos-enabled namespace,
    so the experimenter role needs no ConfigMap write grant at all;
  * the *test* is data: the typed spec is rendered to a small JSON document and
    handed to that script through the TestRun's environment.

The composed ``TestRun`` is self-bounding like every fault CR: the stage list is
finite, so k6 stops generating load on its own even if the agent dies after
apply, and k6 enforces the SLO thresholds itself (``abortOnFail``). What a dead
agent leaves behind is only the finished TestRun and its completed pods.
"""

from __future__ import annotations

import json
import math
import secrets
from functools import cache
from importlib import resources
from typing import Any

import yaml

from chaosagent.faults.chaosmesh import MANAGED_BY_LABEL, MANAGED_BY_VALUE
from chaosagent.load.k6 import K6_API_VERSION
from chaosagent.loadtest.spec import LoadSlo, LoadTestSpec, StepWindow, canonical_url

#: The ConfigMap an operator installs in each chaos-enabled namespace.
SCENARIO_CONFIGMAP = "chaosagent-k6-scenario"
SCENARIO_FILE = "scenario.js"
#: Environment variable the script reads the rendered test from.
SCENARIO_ENV = "CHAOSAGENT_SCENARIO"
#: Label carrying the load-test run id on the TestRun (and, as the ``testid``
#: tag, on every metric k6 emits for it).
TEST_ID_LABEL = "chaosagent.dev/test-id"
#: Seconds of a step's own samples k6 needs before its threshold means anything.
_THRESHOLD_WARMUP_SECONDS = 10
#: Trend statistics k6 exports per series when remote write is on.
_TREND_STATS = "p(95),p(99),avg,max"


@cache
def scenario_script() -> str:
    """The shipped k6 script, exactly as packaged."""
    return resources.files("chaosagent.loadtest").joinpath(SCENARIO_FILE).read_text()


def new_test_id() -> str:
    return secrets.token_hex(6)


def _thresholds(
    slo: LoadSlo | None, windows: tuple[StepWindow, ...]
) -> dict[str, list[dict[str, Any]]]:
    """Per-step k6 thresholds mirroring the SLO, each aborting the test.

    Per step, because a threshold over the whole test would be diluted by the
    easy early steps and trip late. A sub-metric with no samples passes, so
    steps the test never reaches are harmless.

    k6 counts ``delayAbortEval`` from the start of the *test*, so each step's
    delay runs to that step's own start plus the warm-up. A single delay would
    leave every step after the first unprotected: the first slow request of a
    new step would be that step's whole p95, and the runner that saw it would
    abort on its own.
    """
    if slo is None:
        return {}
    thresholds: dict[str, list[dict[str, Any]]] = {}
    for window in windows:
        delay = f"{math.ceil(window.ramp_start) + _THRESHOLD_WARMUP_SECONDS}s"
        if slo.p95_ms is not None:
            thresholds[f"http_req_duration{{step:{window.index}}}"] = [
                {
                    "threshold": f"p(95)<={slo.p95_ms:g}",
                    "abortOnFail": True,
                    "delayAbortEval": delay,
                }
            ]
        if slo.max_error_rate is not None:
            thresholds[f"http_req_failed{{step:{window.index}}}"] = [
                {
                    "threshold": f"rate<={slo.max_error_rate:g}",
                    "abortOnFail": True,
                    "delayAbortEval": delay,
                }
            ]
    return thresholds


def compose_scenario(spec: LoadTestSpec, *, test_id: str) -> dict[str, Any]:
    """Render the spec to the JSON document ``scenario.js`` interprets."""
    stages: list[dict[str, Any]] = []
    for step in spec.profile.expanded():
        if step.ramp_seconds > 0:
            stages.append({"duration": f"{step.ramp_seconds}s", "target": step.users})
        else:
            # A zero-length ramp is a jump: k6 wants a stage, so make it instant.
            stages.append({"duration": "0s", "target": step.users})
        stages.append({"duration": f"{step.hold_seconds}s", "target": step.users})
    names = spec.journey.request_names()
    requests = [
        {
            "name": name,
            "method": request.method,
            "url": canonical_url(request.url, spec.namespace),
            "headers": dict(request.headers),
            "body": request.body,
            "expect": list(request.expected_statuses),
            "think": request.think_seconds,
            "timeout": f"{request.timeout_seconds:g}s",
        }
        for name, request in zip(names, spec.journey.requests, strict=True)
    ]
    windows = spec.profile.windows()
    return {
        "testid": test_id,
        "stages": stages,
        "step_ends": [window.end for window in windows],
        "requests": requests,
        "think": spec.journey.think_time_seconds,
        "thresholds": _thresholds(spec.slo, windows),
    }


def compose_loadtest_run(
    spec: LoadTestSpec,
    *,
    test_id: str,
    name: str | None = None,
    remote_write_url: str | None = None,
    runner_image: str | None = None,
) -> dict[str, Any]:
    """Compose the k6-operator ``TestRun`` for one load test.

    ``remote_write_url`` (the cluster-internal Prometheus remote-write address)
    turns on k6's metric export, which is what fills the per-step latency and
    error columns. Without it the test still runs and still stops itself on an
    SLO breach; only those columns stay empty.
    """
    scenario = compose_scenario(spec, test_id=test_id)
    env: list[dict[str, str]] = [
        {"name": SCENARIO_ENV, "value": json.dumps(scenario, separators=(",", ":"))}
    ]
    # The run id travels as a k6 *command-line* tag: the operator already passes
    # `--tag instance_id=…` to every runner, and command-line tags replace the
    # script's own `options.tags` outright, so a tag set in the script is lost.
    arguments: list[str] = [f"--tag testid={test_id}"]
    if remote_write_url:
        arguments.append("--out experimental-prometheus-rw")
        env += [
            {"name": "K6_PROMETHEUS_RW_SERVER_URL", "value": remote_write_url},
            {"name": "K6_PROMETHEUS_RW_TREND_STATS", "value": _TREND_STATS},
            {"name": "K6_PROMETHEUS_RW_PUSH_INTERVAL", "value": "5s"},
            # Mark series stale when the test ends, so an instant query a
            # moment later does not still see the last step's numbers.
            {"name": "K6_PROMETHEUS_RW_STALE_MARKERS", "value": "true"},
        ]
    runner: dict[str, Any] = {"env": env}
    # The operator's initializer runs `k6 archive` then `k6 inspect` on the
    # script. Unlike `k6 run`, those two ignore the pod's environment unless
    # told otherwise, and without the scenario the script cannot even be
    # parsed — the initializer fails and no load is ever generated.
    initializer: dict[str, Any] = {
        "env": [*env, {"name": "K6_INCLUDE_SYSTEM_ENV_VARS", "value": "true"}]
    }
    if runner_image:
        runner["image"] = runner_image
        initializer["image"] = runner_image
    test_run: dict[str, Any] = {
        "apiVersion": K6_API_VERSION,
        "kind": "TestRun",
        "metadata": {
            "name": name or f"chaosagent-loadtest-{test_id}",
            "namespace": spec.namespace,
            "labels": {MANAGED_BY_LABEL: MANAGED_BY_VALUE, TEST_ID_LABEL: test_id},
        },
        "spec": {
            "parallelism": spec.parallelism,
            # No `cleanup: post`: with it the operator deletes the TestRun the
            # moment it finishes *or errors*, and the lifecycle could no longer
            # tell "k6 aborted on its thresholds" from "k6 never ran". The
            # lifecycle deletes the TestRun itself on every path, and a
            # restarted agent sweeps anything left behind.
            "script": {"configMap": {"name": SCENARIO_CONFIGMAP, "file": SCENARIO_FILE}},
            "runner": runner,
            "initializer": initializer,
        },
    }
    test_run["spec"]["arguments"] = " ".join(arguments)
    return test_run


def compose_scenario_configmap(namespace: str) -> dict[str, Any]:
    """The ConfigMap holding the shipped script, for one namespace.

    Installed by an operator (``chaosagent loadtest-script | kubectl apply``,
    the Helm chart, or ``scripts/kind-up.sh``) — never by the agent, whose
    experimenter role has no ConfigMap write.
    """
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {
            "name": SCENARIO_CONFIGMAP,
            "namespace": namespace,
            "labels": {"app.kubernetes.io/part-of": "chaosagent"},
        },
        "data": {SCENARIO_FILE: scenario_script()},
    }


class _BlockDumper(yaml.SafeDumper):
    """SafeDumper that writes multi-line strings as literal blocks."""


def _represent_str(dumper: yaml.SafeDumper, data: str) -> yaml.ScalarNode:
    style = "|" if "\n" in data else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_BlockDumper.add_representer(str, _represent_str)


def render_scenario_configmap(namespace: str) -> str:
    """:func:`compose_scenario_configmap` as YAML, the script a readable block."""
    return yaml.dump(
        compose_scenario_configmap(namespace),
        Dumper=_BlockDumper,
        sort_keys=False,
        allow_unicode=True,
    )
