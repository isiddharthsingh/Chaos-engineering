"""Composing the k6 TestRun for a load test — pure, so asserted exactly."""

from __future__ import annotations

import json
from typing import Any

from chaosagent.faults.chaosmesh import MANAGED_BY_LABEL, MANAGED_BY_VALUE
from chaosagent.loadtest import (
    SCENARIO_CONFIGMAP,
    SCENARIO_FILE,
    LoadTestSpec,
    compose_loadtest_run,
    compose_scenario,
    compose_scenario_configmap,
    scenario_script,
)
from chaosagent.loadtest.scenario import SCENARIO_ENV, TEST_ID_LABEL, new_test_id


def _spec(**overrides: object) -> LoadTestSpec:
    base: dict[str, object] = {
        "title": "how many shoppers can the frontend hold",
        "target_id": "kind-local",
        "namespace": "boutique",
        "workload": {"kind": "deployment", "name": "frontend"},
        "journey": {
            "requests": [
                {"name": "home", "url": "http://frontend/"},
                {
                    "method": "POST",
                    "url": "http://frontend.boutique.svc:8080/cart",
                    "headers": {"Content-Type": "application/x-www-form-urlencoded"},
                    "body": "product_id=OLJCESPC7Z&quantity=1",
                    "expected_statuses": [200, 302],
                    "think_seconds": 2.0,
                    "timeout_seconds": 10,
                },
            ],
            "think_time_seconds": 1.5,
        },
        "profile": {
            "staircase": {
                "start_users": 10,
                "step_users": 10,
                "max_users": 20,
                "hold_seconds": 60,
                "ramp_seconds": 15,
            }
        },
        "slo": {"p95_ms": 500, "max_error_rate": 0.01},
        "ttl_seconds": 600,
    }
    base.update(overrides)
    return LoadTestSpec.model_validate(base)


def _env(pod: dict[str, Any]) -> dict[str, str]:
    return {entry["name"]: entry["value"] for entry in pod["env"]}


def test_scenario_stages_are_a_ramp_then_a_hold_per_step() -> None:
    scenario = compose_scenario(_spec(), test_id="abc123")
    assert scenario["stages"] == [
        {"duration": "15s", "target": 10},
        {"duration": "60s", "target": 10},
        {"duration": "15s", "target": 20},
        {"duration": "60s", "target": 20},
    ]
    # The script tags each request with the step it ran in from these.
    assert scenario["step_ends"] == [75.0, 150.0]
    assert scenario["think"] == 1.5


def test_scenario_requests_carry_everything_the_script_needs() -> None:
    home, cart = compose_scenario(_spec(), test_id="abc123")["requests"]
    assert home == {
        "name": "home",
        "method": "GET",
        # Bare hosts are namespace-qualified before k6 ever sees them.
        "url": "http://frontend.boutique.svc/",
        "headers": {},
        "body": None,
        "expect": [],
        "think": 0.0,
        "timeout": "30s",
    }
    assert cart["name"] == "r1"
    assert cart["method"] == "POST"
    assert cart["url"] == "http://frontend.boutique.svc:8080/cart"
    assert cart["expect"] == [200, 302]
    assert cart["think"] == 2.0
    assert cart["timeout"] == "10s"


def test_thresholds_mirror_the_slo_per_step_and_abort_the_test() -> None:
    thresholds = compose_scenario(_spec(), test_id="abc123")["thresholds"]
    assert set(thresholds) == {
        "http_req_duration{step:0}",
        "http_req_duration{step:1}",
        "http_req_failed{step:0}",
        "http_req_failed{step:1}",
    }
    assert thresholds["http_req_duration{step:0}"] == [
        {"threshold": "p(95)<=500", "abortOnFail": True, "delayAbortEval": "10s"}
    ]
    assert thresholds["http_req_failed{step:0}"][0]["threshold"] == "rate<=0.01"


def test_each_step_gets_its_own_warm_up_before_k6_may_abort_on_it() -> None:
    # Seen live: k6 counts delayAbortEval from the start of the test, so with a
    # flat "10s" the first slow request of the second step was that step's
    # whole p95, and one of two runners aborted two seconds into it.
    thresholds = compose_scenario(_spec(), test_id="abc123")["thresholds"]

    # Step 1 starts when step 0 (15s ramp + 60s hold) ends, at t=75.
    assert thresholds["http_req_duration{step:1}"][0]["delayAbortEval"] == "85s"
    assert thresholds["http_req_failed{step:1}"][0]["delayAbortEval"] == "85s"


def test_only_the_declared_slo_bounds_become_thresholds() -> None:
    thresholds = compose_scenario(_spec(slo={"max_error_rate": 0.05}), test_id="x")["thresholds"]
    assert set(thresholds) == {"http_req_failed{step:0}", "http_req_failed{step:1}"}


def test_no_slo_means_no_thresholds() -> None:
    spec = _spec(
        slo=None,
        hypotheses=[{"name": "up", "query": "up", "comparator": ">", "threshold": 0}],
    )
    assert compose_scenario(spec, test_id="x")["thresholds"] == {}


def test_testrun_is_labelled_bounded_and_points_at_the_installed_script() -> None:
    run = compose_loadtest_run(_spec(parallelism=3), test_id="abc123")
    assert run["apiVersion"] == "k6.io/v1alpha1"
    assert run["kind"] == "TestRun"
    assert run["metadata"] == {
        "name": "chaosagent-loadtest-abc123",
        "namespace": "boutique",
        "labels": {MANAGED_BY_LABEL: MANAGED_BY_VALUE, TEST_ID_LABEL: "abc123"},
    }
    assert run["spec"]["parallelism"] == 3
    assert run["spec"]["script"] == {
        "configMap": {"name": SCENARIO_CONFIGMAP, "file": SCENARIO_FILE}
    }


def test_testrun_is_not_cleaned_up_by_the_operator() -> None:
    # With `cleanup: post` the operator deletes the TestRun the moment it
    # finishes or errors, and the lifecycle can no longer read which it was
    # (seen live: a failed initializer looked like "still starting").
    assert "cleanup" not in compose_loadtest_run(_spec(), test_id="abc123")["spec"]


def test_the_test_travels_as_data_in_the_environment() -> None:
    run = compose_loadtest_run(_spec(), test_id="abc123")
    scenario = json.loads(_env(run["spec"]["runner"])[SCENARIO_ENV])
    assert scenario == compose_scenario(_spec(), test_id="abc123")


def test_the_initializer_is_told_to_read_the_environment() -> None:
    # `k6 archive` / `k6 inspect` ignore the pod environment unless asked; live,
    # the initializer failed on JSON.parse(undefined) and no load ever ran.
    run = compose_loadtest_run(_spec(), test_id="abc123")
    initializer = _env(run["spec"]["initializer"])
    runner = _env(run["spec"]["runner"])
    assert initializer["K6_INCLUDE_SYSTEM_ENV_VARS"] == "true"
    assert initializer[SCENARIO_ENV] == runner[SCENARIO_ENV]
    assert "K6_INCLUDE_SYSTEM_ENV_VARS" not in runner


def test_the_run_id_is_a_command_line_tag() -> None:
    # The operator passes its own --tag flags, and command-line tags replace the
    # script's options.tags, so the id must travel on the command line too.
    run = compose_loadtest_run(_spec(), test_id="abc123")
    assert run["spec"]["arguments"] == "--tag testid=abc123"


def test_remote_write_turns_on_metric_export() -> None:
    run = compose_loadtest_run(
        _spec(), test_id="abc123", remote_write_url="http://prometheus.monitoring.svc:9090/api/v1/write"
    )
    assert run["spec"]["arguments"] == "--tag testid=abc123 --out experimental-prometheus-rw"
    env = _env(run["spec"]["runner"])
    assert env["K6_PROMETHEUS_RW_SERVER_URL"] == (
        "http://prometheus.monitoring.svc:9090/api/v1/write"
    )
    assert "p(95)" in env["K6_PROMETHEUS_RW_TREND_STATS"]
    assert env["K6_PROMETHEUS_RW_STALE_MARKERS"] == "true"


def test_without_remote_write_nothing_is_exported() -> None:
    run = compose_loadtest_run(_spec(), test_id="abc123")
    assert not any(name.startswith("K6_PROMETHEUS") for name in _env(run["spec"]["runner"]))


def test_runner_image_override_applies_to_runner_and_initializer() -> None:
    run = compose_loadtest_run(_spec(), test_id="abc123", runner_image="mirror.local/k6:2.4.0")
    assert run["spec"]["runner"]["image"] == "mirror.local/k6:2.4.0"
    assert run["spec"]["initializer"]["image"] == "mirror.local/k6:2.4.0"
    default = compose_loadtest_run(_spec(), test_id="abc123")
    assert "image" not in default["spec"]["runner"]
    assert "image" not in default["spec"]["initializer"]


def test_runner_and_initializer_do_not_share_mutable_state() -> None:
    run = compose_loadtest_run(_spec(), test_id="abc123")
    run["spec"]["initializer"]["env"].append({"name": "X", "value": "1"})
    assert "X" not in _env(run["spec"]["runner"])


def test_scenario_configmap_holds_exactly_the_shipped_script() -> None:
    configmap = compose_scenario_configmap("boutique")
    assert configmap["kind"] == "ConfigMap"
    assert configmap["metadata"]["name"] == SCENARIO_CONFIGMAP
    assert configmap["metadata"]["namespace"] == "boutique"
    assert configmap["data"] == {SCENARIO_FILE: scenario_script()}


def test_the_shipped_script_is_generic() -> None:
    script = scenario_script()
    # It interprets data; it must never have a URL or a number of users baked in.
    assert "__ENV.CHAOSAGENT_SCENARIO" in script
    assert "http://" not in script and "https://" not in script
    assert "ramping-vus" in script


def test_test_ids_are_hex_and_unique() -> None:
    first, second = new_test_id(), new_test_id()
    assert first != second
    assert len(first) == 12 and int(first, 16) >= 0
