"""The agent's HTTP API: routing and auth as a function, then over a socket."""

from __future__ import annotations

import http.client
import json
import shutil
import socket
import ssl
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from chaosagent.server import (
    AgentApi,
    AgentClient,
    AgentClientError,
    RunJournal,
    RunKind,
    RunQueue,
    make_server,
)
from chaosagent.server.http import MAX_BODY_BYTES, is_loopback
from server_rig import TOKEN, FakeBackend, finished, make_queue, spec, wait_until

_AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _info() -> dict[str, Any]:
    return {"version": "test", "target": {"id": "kind-local"}}


@pytest.fixture
def served(tmp_path: Path) -> Iterator[tuple[AgentApi, RunQueue, FakeBackend]]:
    queue, backend = make_queue(tmp_path)
    queue.start()
    yield AgentApi(queue, _info, token=TOKEN), queue, backend
    backend.release.set()
    queue.stop(timeout=5)


def _post(api: AgentApi, path: str, payload: object = None, **headers: str) -> Any:
    body = b"" if payload is None else json.dumps(payload).encode()
    return api.handle("POST", path, headers or _AUTH, body)


def _decoded(response: Any) -> Any:
    return json.loads(response.body)


# -- health and auth -----------------------------------------------------------------


def test_health_needs_no_token(served: tuple[AgentApi, RunQueue, FakeBackend]) -> None:
    api, _, _ = served
    assert api.handle("GET", "/healthz", {}).status == 200
    assert api.handle("GET", "/readyz", {}).body == b"ready\n"
    assert api.handle("POST", "/healthz", {}).status == 405


def test_readiness_follows_the_worker(tmp_path: Path) -> None:
    queue, _ = make_queue(tmp_path)  # never started
    response = AgentApi(queue, _info, token=TOKEN).handle("GET", "/readyz", {})
    assert response.status == 503 and b"not running" in response.body


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong"},
        {"Authorization": TOKEN},
        {"Authorization": f"Basic {TOKEN}"},
        {"Authorization": f"Bearer {TOKEN}x"},
        {"Authorization": "Bearer "},
    ],
)
def test_the_api_refuses_a_missing_or_wrong_token(
    served: tuple[AgentApi, RunQueue, FakeBackend], headers: dict[str, str]
) -> None:
    api, queue, _ = served
    for method, path in (("GET", "/api/v1/info"), ("POST", "/api/v1/runs")):
        body = json.dumps({"kind": "experiment", "spec": spec()}).encode()
        response = api.handle(method, path, headers, body)
        assert response.status == 401
        assert ("WWW-Authenticate", 'Bearer realm="chaosagent"') in response.headers
    assert queue.list() == []


def test_the_token_header_is_matched_case_insensitively(
    served: tuple[AgentApi, RunQueue, FakeBackend],
) -> None:
    api, _, _ = served
    assert api.handle("GET", "/api/v1/info", {"authorization": f"bearer {TOKEN}"}).status == 200


def test_an_agent_without_a_token_is_open_and_must_be_loopback_only(tmp_path: Path) -> None:
    # `serve` refuses to bind anything but loopback in this mode.
    queue, _ = make_queue(tmp_path)
    assert AgentApi(queue, _info, token=None).handle("GET", "/api/v1/info", {}).status == 200
    assert is_loopback("127.0.0.1") and is_loopback("::1") and is_loopback("localhost")
    assert not is_loopback("0.0.0.0") and not is_loopback("10.0.0.7")  # noqa: S104


# -- runs ------------------------------------------------------------------------------


def test_info_reports_scope_and_queue_depth(
    served: tuple[AgentApi, RunQueue, FakeBackend],
) -> None:
    api, _, _ = served
    info = _decoded(api.handle("GET", "/api/v1/info", _AUTH))
    assert info["target"] == {"id": "kind-local"}
    assert info["queue"] == {"queued": 0, "running": 0, "total": 0}


def test_submitting_a_run_is_accepted_and_locatable(
    served: tuple[AgentApi, RunQueue, FakeBackend],
) -> None:
    api, queue, _ = served
    response = _post(api, "/api/v1/runs", {"kind": "loadtest", "spec": spec("ramp")})

    assert response.status == 202
    accepted = _decoded(response)
    assert accepted["kind"] == "loadtest" and accepted["title"] == "ramp"
    assert "spec" not in accepted and "report" not in accepted
    assert ("Location", f"/api/v1/runs/{accepted['id']}") in response.headers

    finished(queue, accepted["id"])
    record = _decoded(api.handle("GET", f"/api/v1/runs/{accepted['id']}", _AUTH))
    assert record["status"] == "finished" and record["exit_code"] == 0
    assert record["spec"]["title"] == "ramp" and record["report"] == {"title": "ramp"}
    text = api.handle("GET", f"/api/v1/runs/{accepted['id']}/report", _AUTH)
    assert text.status == 200 and text.body == b"report for ramp\n"
    assert text.content_type.startswith("text/plain")


def test_dry_run_is_passed_through(served: tuple[AgentApi, RunQueue, FakeBackend]) -> None:
    api, queue, backend = served
    accepted = _decoded(
        _post(api, "/api/v1/runs", {"kind": "capacity", "spec": spec(), "dry_run": True})
    )
    assert accepted["dry_run"] is True
    finished(queue, accepted["id"])
    assert backend.dry_runs == [True]


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (b"{not json", "not valid JSON"),
        (b"[1, 2]", "expected a JSON object"),
        (b"", "expected a JSON object"),
        (json.dumps({"kind": "loadtest"}).encode(), "spec must be a JSON object"),
        (json.dumps({"kind": "loadtest", "spec": "x"}).encode(), "spec must be a JSON object"),
        (json.dumps({"kind": "stress", "spec": {}}).encode(), "unknown run kind 'stress'"),
        (json.dumps({"spec": {"title": "t"}}).encode(), "unknown run kind None"),
        (
            json.dumps({"kind": "loadtest", "spec": {"namespace": "b"}}).encode(),
            "title: Field required",
        ),
        (
            json.dumps({"kind": "loadtest", "spec": {"title": "t"}, "dry_run": "yes"}).encode(),
            "dry_run must be true or false",
        ),
        (
            json.dumps({"kind": "loadtest", "spec": {"title": "t"}, "target": "x"}).encode(),
            "unknown field(s): target",
        ),
    ],
)
def test_a_bad_submission_is_a_400_that_says_why(
    served: tuple[AgentApi, RunQueue, FakeBackend], payload: bytes, reason: str
) -> None:
    api, queue, _ = served
    response = api.handle("POST", "/api/v1/runs", _AUTH, payload)
    assert response.status == 400
    assert reason in _decoded(response)["error"]
    assert queue.list() == []


def test_a_full_queue_is_a_429(tmp_path: Path) -> None:
    queue, _ = make_queue(tmp_path, max_queued=1)
    api = AgentApi(queue, _info, token=TOKEN)
    assert _post(api, "/api/v1/runs", {"kind": "loadtest", "spec": spec("a")}).status == 202
    response = _post(api, "/api/v1/runs", {"kind": "loadtest", "spec": spec("b")})
    assert response.status == 429 and ("Retry-After", "30") in response.headers


def test_a_run_the_agent_cannot_record_is_a_503(
    served: tuple[AgentApi, RunQueue, FakeBackend], monkeypatch: pytest.MonkeyPatch
) -> None:
    api, queue, _ = served

    def full(self: RunJournal, record: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(RunJournal, "save", full)
    response = _post(api, "/api/v1/runs", {"kind": "loadtest", "spec": spec()})

    assert response.status == 503
    assert "could not record the run" in _decoded(response)["error"]
    assert queue.list() == []


def test_listing_runs_is_brief_and_limited(served: tuple[AgentApi, RunQueue, FakeBackend]) -> None:
    api, queue, _ = served
    for title in ("a", "b"):
        finished(queue, queue.submit(RunKind.LOADTEST, spec(title)).id)

    runs = _decoded(api.handle("GET", "/api/v1/runs", _AUTH))["runs"]
    assert [run["title"] for run in runs] == ["b", "a"]
    assert all("spec" not in run and "report" not in run and "text" not in run for run in runs)
    assert len(_decoded(api.handle("GET", "/api/v1/runs?limit=1", _AUTH))["runs"]) == 1
    assert api.handle("GET", "/api/v1/runs?limit=many", _AUTH).status == 400


def test_a_report_is_not_available_until_the_run_ends(
    served: tuple[AgentApi, RunQueue, FakeBackend],
) -> None:
    api, _, backend = served
    accepted = _decoded(
        _post(api, "/api/v1/runs", {"kind": "loadtest", "spec": spec(behaviour="block")})
    )
    assert backend.started.wait(5)
    response = api.handle("GET", f"/api/v1/runs/{accepted['id']}/report", _AUTH)
    assert response.status == 409 and "no report yet (status: running)" in str(response.body)


def test_aborting_over_the_api_stops_the_run(
    served: tuple[AgentApi, RunQueue, FakeBackend],
) -> None:
    api, queue, backend = served
    accepted = _decoded(
        _post(api, "/api/v1/runs", {"kind": "loadtest", "spec": spec(behaviour="block")})
    )
    assert backend.started.wait(5)

    response = _post(api, f"/api/v1/runs/{accepted['id']}/abort")

    assert response.status == 202
    assert finished(queue, accepted["id"]).status.value == "aborted"
    assert backend.torn_down == ["probe"]


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("GET", "/api/v1/runs/nope", 404),
        ("GET", "/api/v1/runs/nope/report", 404),
        ("POST", "/api/v1/runs/nope/abort", 404),
        ("GET", "/api/v1/nothing", 404),
        ("GET", "/api/v1", 404),
        ("GET", "/api/v1/runs/a/b/c", 404),
        ("GET", "/", 404),
        ("GET", "/api/v1x/info", 404),
        ("DELETE", "/api/v1/runs", 405),
        ("POST", "/api/v1/info", 405),
        ("POST", "/api/v1/runs/nope", 405),
        ("POST", "/api/v1/runs/nope/report", 405),
        ("GET", "/api/v1/runs/nope/abort", 405),
    ],
)
def test_unknown_routes_and_methods(
    served: tuple[AgentApi, RunQueue, FakeBackend], method: str, path: str, status: int
) -> None:
    api, _, _ = served
    assert api.handle(method, path, _AUTH).status == status


def test_a_trailing_slash_is_tolerated(served: tuple[AgentApi, RunQueue, FakeBackend]) -> None:
    api, _, _ = served
    assert api.handle("GET", "/api/v1/runs/", _AUTH).status == 200


# -- over a real socket ------------------------------------------------------------------


@pytest.fixture
def live(tmp_path: Path) -> Iterator[tuple[str, RunQueue, FakeBackend]]:
    queue, backend = make_queue(tmp_path)
    queue.start()
    server = make_server(AgentApi(queue, _info, token=TOKEN), "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    yield f"http://{host}:{port}", queue, backend
    backend.release.set()
    queue.stop(timeout=5)
    server.shutdown()
    server.server_close()


def test_the_client_submits_waits_and_reads_the_report(
    live: tuple[str, RunQueue, FakeBackend],
) -> None:
    url, _, _ = live
    seen: list[str] = []
    with AgentClient(url, TOKEN) as client:
        assert client.info()["target"] == {"id": "kind-local"}
        accepted = client.submit("loadtest", spec("ramp", exit_code=3))
        record = client.wait(accepted["id"], poll_seconds=0.01, on_status=seen.append)

        assert record["status"] == "finished" and record["exit_code"] == 3
        assert record["text"] == "report for ramp"
        assert seen[-1] == "finished" and len(seen) == len(set(seen))
        assert [run["id"] for run in client.list()] == [accepted["id"]]
        assert client.get(accepted["id"])["report"] == {"title": "ramp"}


def test_the_client_can_abort(live: tuple[str, RunQueue, FakeBackend]) -> None:
    url, queue, backend = live
    with AgentClient(url, TOKEN) as client:
        accepted = client.submit("experiment", spec(behaviour="block"))
        assert backend.started.wait(5)
        client.abort(accepted["id"])
        assert client.wait(accepted["id"], poll_seconds=0.01)["status"] == "aborted"


def test_the_client_surfaces_the_agents_reason(live: tuple[str, RunQueue, FakeBackend]) -> None:
    url, _, _ = live
    with AgentClient(url, "wrong-token") as client, pytest.raises(AgentClientError) as error:
        client.info()
    assert error.value.status == 401 and "bearer token is required" in str(error.value)

    with AgentClient(url, TOKEN) as client, pytest.raises(AgentClientError) as error:
        client.submit("loadtest", {"namespace": "boutique"})
    assert error.value.status == 400 and "title: Field required" in str(error.value)

    with AgentClient(url, TOKEN) as client, pytest.raises(AgentClientError) as error:
        client.get("nope")
    assert error.value.status == 404


def test_an_unreachable_agent_is_a_readable_error() -> None:
    with (
        AgentClient("http://127.0.0.1:9", TOKEN, timeout_seconds=1) as client,
        pytest.raises(AgentClientError, match="could not reach the agent at http://127.0.0.1:9"),
    ):
        client.info()


def _raw(url: str) -> http.client.HTTPConnection:
    host, port = url.removeprefix("http://").split(":")
    return http.client.HTTPConnection(host, int(port), timeout=5)


def test_the_server_identifies_only_as_chaosagent(live: tuple[str, RunQueue, FakeBackend]) -> None:
    url, _, _ = live
    connection = _raw(url)
    connection.request("GET", "/healthz")
    response = connection.getresponse()
    assert response.status == 200 and response.read() == b"ok\n"
    assert response.getheader("Server") == "chaosagent"
    assert response.getheader("Cache-Control") == "no-store"
    connection.close()


def test_an_oversized_body_is_refused_without_being_read(
    live: tuple[str, RunQueue, FakeBackend],
) -> None:
    url, queue, _ = live
    connection = _raw(url)
    connection.putrequest("POST", "/api/v1/runs")
    connection.putheader("Authorization", f"Bearer {TOKEN}")
    connection.putheader("Content-Length", str(MAX_BODY_BYTES + 1))
    connection.endheaders()
    response = connection.getresponse()
    assert response.status == 413 and response.getheader("Connection") == "close"
    connection.close()
    assert queue.list() == []


@pytest.mark.parametrize(
    ("header", "value", "status"),
    [
        ("Transfer-Encoding", "chunked", 411),
        ("Content-Length", "abc", 400),
        ("Content-Length", "-5", 400),
    ],
)
def test_a_malformed_body_framing_is_refused(
    live: tuple[str, RunQueue, FakeBackend], header: str, value: str, status: int
) -> None:
    url, _, _ = live
    connection = _raw(url)
    connection.putrequest("POST", "/api/v1/runs")
    connection.putheader("Authorization", f"Bearer {TOKEN}")
    connection.putheader(header, value)
    connection.endheaders()
    assert connection.getresponse().status == status
    connection.close()


def test_a_keep_alive_connection_serves_several_requests(
    live: tuple[str, RunQueue, FakeBackend],
) -> None:
    url, queue, _ = live
    connection = _raw(url)
    body = json.dumps({"kind": "loadtest", "spec": spec("kept-alive")})
    headers = {**_AUTH, "Content-Type": "application/json"}
    connection.request("POST", "/api/v1/runs", body=body, headers=headers)
    accepted = json.loads(connection.getresponse().read())
    wait_until(lambda: queue.get(accepted["id"]).status.is_terminal)
    connection.request("GET", f"/api/v1/runs/{accepted['id']}", headers=_AUTH)
    assert json.loads(connection.getresponse().read())["status"] == "finished"
    connection.close()


def test_a_handler_bug_is_a_500_not_a_dead_connection(tmp_path: Path) -> None:
    queue, _ = make_queue(tmp_path)

    def broken() -> dict[str, Any]:
        raise RuntimeError("info exploded")

    server = make_server(AgentApi(queue, broken, token=None), "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        connection.request("GET", "/api/v1/info")
        response = connection.getresponse()
        assert response.status == 500
        assert json.loads(response.read()) == {"error": "internal error"}
        connection.close()
    finally:
        server.shutdown()
        server.server_close()


# -- TLS -----------------------------------------------------------------------------


@pytest.fixture
def tls_files(tmp_path: Path) -> tuple[Path, Path]:
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("openssl is needed to make a throwaway certificate")
    cert, key = tmp_path / "tls.crt", tmp_path / "tls.key"
    subprocess.run(
        [
            openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
            "-keyout", str(key), "-out", str(cert),
        ],  # fmt: skip
        check=True,
        capture_output=True,
    )
    return cert, key


def test_a_silent_tls_client_does_not_block_other_callers(
    tmp_path: Path, tls_files: tuple[Path, Path]
) -> None:
    cert, key = tls_files
    queue, backend = make_queue(tmp_path)
    queue.start()
    server = make_server(
        AgentApi(queue, _info, token=TOKEN), "127.0.0.1", 0, tls_cert=cert, tls_key=key
    )
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    host, port = server.server_address[:2]
    # Connects and never starts the handshake — a port scanner, a stuck client.
    silent = socket.create_connection((host, port), timeout=5)
    try:
        trusting = ssl.create_default_context(cafile=str(cert))
        connection = http.client.HTTPSConnection(host, port, context=trusting, timeout=5)
        connection.request("GET", "/healthz")
        response = connection.getresponse()
        assert (response.status, response.read()) == (200, b"ok\n")
        connection.close()
    finally:
        silent.close()
        backend.release.set()
        queue.stop(timeout=5)
        server.shutdown()
        server.server_close()
