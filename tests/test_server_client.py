"""The agent client's wait loop when the path to the agent is not perfect."""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from chaosagent.server import AgentClient, AgentClientError
from chaosagent.server.client import MAX_POLL_FAILURES
from fakes import FakeClock

Reply = httpx.Response | Exception


def _client(replies: list[Reply]) -> tuple[AgentClient, Callable[[], int]]:
    """A client whose polls get ``replies`` in order; the last one repeats."""
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        reply = replies[min(calls["count"], len(replies) - 1)]
        calls["count"] += 1
        if isinstance(reply, Exception):
            raise reply
        return reply

    client = AgentClient("http://agent.test", "token", transport=httpx.MockTransport(handler))
    return client, lambda: calls["count"]


def _status(status: str) -> httpx.Response:
    return httpx.Response(200, json={"id": "r1", "status": status})


def test_wait_rides_out_a_dropped_connection_and_a_bad_gateway() -> None:
    # Seen with a port-forward that reset mid-run: the run was fine, the
    # command watching it was not.
    client, calls = _client(
        [
            _status("running"),
            httpx.ConnectError("connection reset"),
            httpx.Response(502, text="bad gateway"),
            _status("running"),
            _status("finished"),
        ]
    )
    clock = FakeClock()
    seen: list[str] = []

    record = client.wait("r1", clock=clock, poll_seconds=2.0, on_status=seen.append)

    assert record["status"] == "finished" and seen == ["running", "finished"]
    assert calls() == 5 and clock.sleeps == [2.0] * 4


def test_wait_gives_up_after_too_many_failures_in_a_row_and_says_the_run_goes_on() -> None:
    client, calls = _client([_status("running"), httpx.ConnectError("no route to host")])

    with pytest.raises(AgentClientError) as error:
        client.wait("r1", clock=FakeClock(), poll_seconds=1.0)

    assert "lost contact with the agent while waiting for run r1" in str(error.value)
    assert "chaosagent agent show r1" in str(error.value)
    assert calls() == 1 + MAX_POLL_FAILURES + 1


def test_the_failure_budget_is_for_failures_in_a_row() -> None:
    blip: list[Reply] = [httpx.ConnectError("reset"), _status("running")]
    client, _ = _client(blip * (MAX_POLL_FAILURES + 2) + [_status("finished")])

    assert client.wait("r1", clock=FakeClock(), poll_seconds=1.0)["status"] == "finished"


@pytest.mark.parametrize("status", [401, 404])
def test_wait_does_not_retry_an_answer_from_the_agent(status: int) -> None:
    client, calls = _client([httpx.Response(status, json={"error": "no"})])

    with pytest.raises(AgentClientError) as error:
        client.wait("r1", clock=FakeClock(), poll_seconds=1.0)

    assert error.value.status == status and calls() == 1
