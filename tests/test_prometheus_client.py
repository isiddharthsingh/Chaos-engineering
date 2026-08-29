"""PrometheusClient over the HTTP API, exercised through httpx.MockTransport."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from chaosagent.observe import PrometheusClient, PrometheusError
from chaosagent.observe.prometheus import KEEPALIVE_EXPIRY_SECONDS


def _success(result: list[dict[str, Any]], result_type: str = "vector") -> httpx.Response:
    payload = {"status": "success", "data": {"resultType": result_type, "result": result}}
    return httpx.Response(200, json=payload)


def _client(handler: Any) -> PrometheusClient:
    return PrometheusClient(
        "http://prometheus.local:9090", transport=httpx.MockTransport(handler)
    )


def test_instant_sends_query_and_returns_result() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["params"] = dict(request.url.params)
        return _success([{"metric": {"pod": "cart-1"}, "value": [1720000000.0, "1"]}])

    client = _client(handler)
    result = client.instant("up{job='cartservice'}")
    assert seen["path"] == "/api/v1/query"
    assert seen["params"] == {"query": "up{job='cartservice'}"}
    assert result[0]["metric"] == {"pod": "cart-1"}
    client.close()


def test_instant_passes_evaluation_time() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        return _success([])

    _client(handler).instant("up", at=1720000123.5)
    assert seen["params"]["time"] == "1720000123.5"


def test_range_sends_window_params() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["params"] = dict(request.url.params)
        return _success(
            [{"metric": {}, "values": [[1720000000.0, "1"], [1720000005.0, "0"]]}],
            result_type="matrix",
        )

    result = _client(handler).range("up", start=1720000000.0, end=1720000060.0, step_seconds=5)
    assert seen["path"] == "/api/v1/query_range"
    assert seen["params"] == {
        "query": "up",
        "start": "1720000000.0",
        "end": "1720000060.0",
        "step": "5",
    }
    assert len(result[0]["values"]) == 2


def test_scalar_returns_first_sample_as_float() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _success([{"metric": {}, "value": [1720000000.0, "3.5"]}])

    assert _client(handler).scalar("replicas") == 3.5


def test_scalar_returns_none_on_empty_result() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _success([])

    assert _client(handler).scalar("absent_metric") is None


def test_scalar_rejects_multi_series_results() -> None:
    # An unaggregated query that matches several series is ambiguous: reducing
    # to an arbitrary one could hide a breach in the series under fault.
    def handler(request: httpx.Request) -> httpx.Response:
        return _success(
            [
                {"metric": {"deployment": "a"}, "value": [1720000000.0, "1"]},
                {"metric": {"deployment": "b"}, "value": [1720000000.0, "0"]},
            ]
        )

    with pytest.raises(PrometheusError, match="2 series"):
        _client(handler).scalar("kube_deployment_status_replicas_available")


def test_http_error_status_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="overloaded")

    with pytest.raises(PrometheusError, match="503"):
        _client(handler).instant("up")


def test_prometheus_error_status_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"status": "error", "errorType": "bad_data", "error": "parse error"}
        )

    with pytest.raises(PrometheusError, match="parse error"):
        _client(handler).instant("up{")


def test_transport_failure_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    with pytest.raises(PrometheusError, match="connection refused"):
        _client(handler).instant("up")


def test_malformed_body_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not json")

    with pytest.raises(PrometheusError):
        _client(handler).instant("up")


def test_malformed_sample_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps({"status": "success", "data": {"result": [{"metric": {}}]}})
        )

    with pytest.raises(PrometheusError):
        _client(handler).scalar("up")


def test_pooled_connection_outlives_an_observe_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The observe loops sample every ~5s. If the idle keep-alive expiry were
    # shorter than that, every tick would open a new connection — and through
    # a kubectl port-forward each new connection is a stream the (possibly
    # stressed) API server must set up before the request can even start.
    # httpx applies Limits only to its own transport (a MockTransport bypasses
    # the pool), so record the constructor call rather than reaching into
    # httpx/httpcore internals.
    assert KEEPALIVE_EXPIRY_SECONDS >= 60
    seen: dict[str, Any] = {}
    real_client = httpx.Client

    def recording_client(**kwargs: Any) -> httpx.Client:
        seen.update(kwargs)
        return real_client(**kwargs)

    monkeypatch.setattr("chaosagent.observe.prometheus.httpx.Client", recording_client)
    client = PrometheusClient("http://prom.local:9090")
    assert seen["limits"].keepalive_expiry == KEEPALIVE_EXPIRY_SECONDS
    client.close()


def test_a_stale_keepalive_connection_is_retried_once() -> None:
    # A server FIN can race the reuse of a long-lived pooled connection; the
    # first write then fails with RemoteProtocolError. One retry on a fresh
    # connection is the right client behaviour for an idempotent GET.
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        return _success([{"metric": {}, "value": [1720000000.0, "1"]}])

    assert _client(handler).scalar("up") == 1.0
    assert calls["n"] == 2


def test_a_connection_that_keeps_dropping_still_fails() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.RemoteProtocolError("Server disconnected without sending a response.")

    with pytest.raises(PrometheusError):
        _client(handler).scalar("up")
