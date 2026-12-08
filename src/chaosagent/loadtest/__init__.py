"""Load tests — "how many users can this hold before it has to scale?".

A typed spec (a user journey, a step profile, an SLO) is run as one k6-operator
TestRun through the same spine as every other state change: registry -> policy
engine -> permission gate -> server-side dry-run -> executor, with a
deterministic stop on the breaching tick.
"""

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
    "HttpRequest",
    "LoadProfile",
    "LoadSlo",
    "LoadStep",
    "LoadTestSpec",
    "Staircase",
    "UserJourney",
]
