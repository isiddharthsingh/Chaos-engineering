"""The in-cluster agent — the same lifecycles, reachable over HTTP.

Install it once in a cluster and submit tests to it instead of running them
from a workstation: ``chaosagent serve`` in a pod, ``chaosagent agent submit``
from anywhere that can reach it. It executes one run at a time through the
unchanged spine (registry -> policy engine -> permission gate -> server-side
dry-run -> executor) and keeps a record of every run and its report.
"""

from chaosagent.server.backend import AgentBackend, AgentConfig, DepsFactory, LiveDepsFactory
from chaosagent.server.client import AgentClient, AgentClientError
from chaosagent.server.http import AgentApi, Response, make_server
from chaosagent.server.runs import (
    AbortableClock,
    QueueFullError,
    RunAborted,
    RunBackend,
    RunJournal,
    RunKind,
    RunNotFoundError,
    RunOutcome,
    RunQueue,
    RunRecord,
    RunStatus,
    ValidatedSpec,
)

__all__ = [
    "AbortableClock",
    "AgentApi",
    "AgentBackend",
    "AgentClient",
    "AgentClientError",
    "AgentConfig",
    "DepsFactory",
    "LiveDepsFactory",
    "QueueFullError",
    "Response",
    "RunAborted",
    "RunBackend",
    "RunJournal",
    "RunKind",
    "RunNotFoundError",
    "RunOutcome",
    "RunQueue",
    "RunRecord",
    "RunStatus",
    "ValidatedSpec",
    "make_server",
]
