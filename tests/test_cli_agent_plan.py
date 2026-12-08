"""`chaosagent agent plan`: a spec for the cluster an installed agent serves."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from chaosagent import cli
from chaosagent.domain.enums import EnvironmentTier
from chaosagent.domain.policy import PolicyConfig
from chaosagent.server import AgentApi, agent_cli, make_server
from loadtest_rig import load_spec as spec_model
from server_rig import (
    TOKEN,
    make_queue,
)

# -- agent plan: a spec for the cluster the agent serves --------------------------------

_INFO = {
    "version": "test",
    "target": {
        "id": "kind-local",
        "name": "Local kind rig",
        "environment": "dev",
        "provider": "kind",
        "namespaces": ["boutique"],
    },
}


@pytest.fixture
def described_agent(tmp_path: Path) -> Iterator[tuple[list[str], dict[str, object]]]:
    """An agent whose info can be edited by the test."""
    info: dict[str, object] = json.loads(json.dumps(_INFO))
    queue, _ = make_queue(tmp_path)
    server = make_server(AgentApi(queue, lambda: info, token=TOKEN), "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN + "\n")
    url = f"http://127.0.0.1:{server.server_address[1]}"
    yield ["agent", "--url", url, "--token-file", str(token_file)], info
    server.shutdown()
    server.server_close()


def _plan(base: list[str], *extra: str, namespace: str = "boutique") -> int:
    return cli.main(
        [*base, "plan", "--kind", "loadtest", "--namespace", namespace,
         "--intent", "how many users before it scales", *extra]  # fmt: skip
    )


def test_agent_plan_designs_a_spec_for_the_cluster_the_agent_serves(
    described_agent: tuple[list[str], dict[str, object]],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, _ = described_agent
    calls: list[dict[str, object]] = []

    def plan(intent: str, **scope: object) -> object:
        calls.append({"intent": intent, **scope})
        return spec_model()

    monkeypatch.setitem(agent_cli.PLANNERS, "loadtest", plan)
    output = tmp_path / "planned.json"

    assert _plan(base, "--model", "some-model", "--output", str(output)) == 0

    (call,) = calls
    target = call["target"]
    assert (target.id, target.provider, target.environment) == (  # type: ignore[attr-defined]
        "kind-local",
        "kind",
        EnvironmentTier.DEV,
    )
    assert call["namespace"] == "boutique" and call["model"] == "some-model"
    assert json.loads(output.read_text())["workload"]["name"] == "frontend"
    assert f"chaosagent agent submit --spec {output}" in capsys.readouterr().out

    assert _plan(base) == 0  # without --output the spec itself is printed
    assert json.loads(capsys.readouterr().out)["title"] == spec_model().title


def test_agent_plan_refuses_a_namespace_the_agent_may_not_act_in(
    described_agent: tuple[list[str], dict[str, object]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, _ = described_agent
    monkeypatch.setitem(agent_cli.PLANNERS, "loadtest", lambda *a, **k: pytest.fail("planned"))
    assert _plan(base, namespace="payments") == 2
    assert "outside what the agent may act in: boutique" in capsys.readouterr().err


def test_agent_plan_reports_a_planner_failure_and_an_agent_it_cannot_read(
    described_agent: tuple[list[str], dict[str, object]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, info = described_agent
    monkeypatch.setitem(agent_cli.PLANNERS, "loadtest", lambda *a, **k: "planner failed: no")
    assert _plan(base) == 1
    assert "error: planner failed: no" in capsys.readouterr().err

    del info["target"]
    assert _plan(base) == 1
    assert "did not describe its target" in capsys.readouterr().err

    assert _plan(["agent", "--url", base[2]]) == 1  # no token: the agent refuses
    assert "401" in capsys.readouterr().err


def test_agent_plan_designs_inside_the_caps_the_agent_reports(
    described_agent: tuple[list[str], dict[str, object]], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The agent judges the run, so its caps — not this machine's defaults —
    # are what the planner must be told. A cap this version does not know is
    # ignored rather than fatal.
    base, info = described_agent
    seen: list[object] = []

    def plan(intent: str, **scope: object) -> object:
        seen.append(scope["policy"])
        return spec_model()

    monkeypatch.setitem(agent_cli.PLANNERS, "loadtest", plan)
    info["policy"] = {"max_load_users": 200, "max_load_parallelism": 2, "a_future_cap": 7}
    assert _plan(base) == 0
    del info["policy"]  # an older agent: the planner falls back to its own defaults
    assert _plan(base) == 0

    caps, missing = seen
    assert isinstance(caps, PolicyConfig)
    assert (caps.max_load_users, caps.max_load_parallelism) == (200, 2)
    assert caps.max_ttl_seconds == PolicyConfig().max_ttl_seconds
    assert missing is None
