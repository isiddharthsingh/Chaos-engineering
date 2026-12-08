"""Load tests — "how many users can this hold before it has to scale?".

A typed spec (a user journey, a step profile, an SLO) is run as one k6-operator
TestRun through the same spine as every other state change: registry -> policy
engine -> permission gate -> server-side dry-run -> executor, with a
deterministic stop on the breaching tick.
"""

from chaosagent.loadtest.lifecycle import run_loadtest_lifecycle
from chaosagent.loadtest.run import (
    LoadSample,
    LoadTestDeps,
    LoadTestRun,
    LoadTestState,
    ScaleEvent,
    StopReason,
)
from chaosagent.loadtest.scenario import (
    SCENARIO_CONFIGMAP,
    SCENARIO_FILE,
    compose_loadtest_run,
    compose_scenario,
    compose_scenario_configmap,
    render_scenario_configmap,
    scenario_script,
)
from chaosagent.loadtest.spec import (
    HttpRequest,
    LoadProfile,
    LoadSlo,
    LoadStep,
    LoadTestSpec,
    Staircase,
    UserJourney,
)

__all__ = [
    "SCENARIO_CONFIGMAP",
    "SCENARIO_FILE",
    "HttpRequest",
    "LoadProfile",
    "LoadSample",
    "LoadSlo",
    "LoadStep",
    "LoadTestDeps",
    "LoadTestRun",
    "LoadTestSpec",
    "LoadTestState",
    "ScaleEvent",
    "Staircase",
    "StopReason",
    "UserJourney",
    "compose_loadtest_run",
    "compose_scenario",
    "compose_scenario_configmap",
    "render_scenario_configmap",
    "run_loadtest_lifecycle",
    "scenario_script",
]
