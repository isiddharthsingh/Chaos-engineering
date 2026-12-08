"""The agent's HTTP API — a thin, authenticated front for the run queue.

    GET  /healthz                    the process is up            (no auth)
    GET  /readyz                     the worker is running        (no auth)
    GET  /api/v1/info                what this agent may act on
    GET  /api/v1/runs[?limit=N]      recent runs, newest first
    POST /api/v1/runs                {"kind", "spec", "dry_run"}  -> 202
    GET  /api/v1/runs/{id}           one run, with its report
    GET  /api/v1/runs/{id}/report    the report as text
    POST /api/v1/runs/{id}/abort     stop it and tear down

Routing lives in :class:`AgentApi`, which knows nothing about sockets, so it is
tested as a plain function; :func:`make_server` adapts it to the standard
library's threading HTTP server (no web framework to install or patch).

This API can start faults and load in a cluster, so every ``/api/`` route needs
the bearer token. An agent without a token must be bound to loopback — that is
enforced where the server is built, not here.
"""

from __future__ import annotations

import hmac
import json
import logging
import ssl
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from chaosagent.server.runs import (
    QueueFullError,
    RunNotFoundError,
    RunQueue,
    RunStoreError,
    dump_json,
    parse_kind,
)

log = logging.getLogger("chaosagent.server")

#: Largest request body accepted. A spec is a few kilobytes.
MAX_BODY_BYTES = 256 * 1024
#: Seconds a connection may sit idle mid-request before it is dropped.
SOCKET_TIMEOUT_SECONDS = 30
_API = "/api/v1"


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes
    content_type: str = "application/json"
    headers: tuple[tuple[str, str], ...] = ()


def _json(status: int, payload: object, *, headers: tuple[tuple[str, str], ...] = ()) -> Response:
    return Response(status=status, body=dump_json(payload), headers=headers)


def _error(
    status: int, message: str, *, headers: tuple[tuple[str, str], ...] = ()
) -> Response:
    return _json(status, {"error": message}, headers=headers)


def _text(status: int, text: str) -> Response:
    return Response(
        status=status, body=text.encode(), content_type="text/plain; charset=utf-8"
    )


class AgentApi:
    """Method + path + headers + body in, a :class:`Response` out."""

    def __init__(
        self,
        queue: RunQueue,
        info: Callable[[], dict[str, Any]],
        *,
        token: str | None,
    ) -> None:
        self._queue = queue
        self._info = info
        self._token = token.encode() if token else None

    def handle(
        self, method: str, target: str, headers: Mapping[str, str], body: bytes = b""
    ) -> Response:
        url = urlsplit(target)
        path = url.path.rstrip("/") or "/"
        if path == "/healthz":
            return _text(200, "ok\n") if method == "GET" else _error(405, "method not allowed")
        if path == "/readyz":
            if method != "GET":
                return _error(405, "method not allowed")
            if self._queue.alive:
                return _text(200, "ready\n")
            return _text(503, "the run worker is not running\n")
        if path != _API and not path.startswith(_API + "/"):
            return _error(404, "not found")
        if not self._authorized({name.lower(): value for name, value in headers.items()}):
            return _error(
                401,
                "a valid bearer token is required",
                headers=(("WWW-Authenticate", 'Bearer realm="chaosagent"'),),
            )
        parts = [part for part in path[len(_API) :].split("/") if part]
        try:
            return self._route(method, parts, parse_qs(url.query), body)
        except RunNotFoundError:
            return _error(404, "no such run")

    # -- internals ---------------------------------------------------------------

    def _authorized(self, headers: Mapping[str, str]) -> bool:
        if self._token is None:
            return True
        scheme, _, presented = headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer":
            return False
        return hmac.compare_digest(presented.strip().encode(), self._token)

    def _route(
        self, method: str, parts: list[str], query: dict[str, list[str]], body: bytes
    ) -> Response:
        if parts == ["info"]:
            if method != "GET":
                return _error(405, "method not allowed")
            return _json(200, {**self._info(), "queue": self._queue.counts()})
        if parts == ["runs"]:
            if method == "GET":
                return self._list(query)
            if method == "POST":
                return self._submit(body)
            return _error(405, "method not allowed")
        if len(parts) == 2 and parts[0] == "runs":
            if method != "GET":
                return _error(405, "method not allowed")
            return _json(200, self._queue.get(parts[1]).model_dump(mode="json"))
        if len(parts) == 3 and parts[0] == "runs" and parts[2] == "report":
            if method != "GET":
                return _error(405, "method not allowed")
            record = self._queue.get(parts[1])
            if record.text is None:
                return _error(409, f"run {record.id} has no report yet (status: {record.status})")
            return _text(200, record.text + "\n")
        if len(parts) == 3 and parts[0] == "runs" and parts[2] == "abort":
            if method != "POST":
                return _error(405, "method not allowed")
            return _json(202, self._queue.abort(parts[1]).brief())
        return _error(404, "not found")

    def _list(self, query: dict[str, list[str]]) -> Response:
        try:
            limit = int(query.get("limit", ["50"])[0])
        except ValueError:
            return _error(400, "limit must be an integer")
        runs = [record.brief() for record in self._queue.list(limit=min(max(limit, 1), 200))]
        return _json(200, {"runs": runs})

    def _submit(self, body: bytes) -> Response:
        try:
            request = json.loads(body or b"null")
        except ValueError:
            return _error(400, "the request body is not valid JSON")
        if not isinstance(request, dict):
            return _error(400, 'expected a JSON object: {"kind": ..., "spec": {...}}')
        unknown = sorted(set(request) - {"kind", "spec", "dry_run"})
        if unknown:
            return _error(400, f"unknown field(s): {', '.join(unknown)}")
        dry_run = request.get("dry_run", False)
        if not isinstance(dry_run, bool):
            return _error(400, "dry_run must be true or false")
        spec = request.get("spec")
        if not isinstance(spec, dict):
            return _error(400, "spec must be a JSON object")
        try:
            record = self._queue.submit(parse_kind(request.get("kind")), spec, dry_run=dry_run)
        except ValueError as exc:
            return _error(400, str(exc))
        except QueueFullError as exc:
            return _error(429, str(exc), headers=(("Retry-After", "30"),))
        except RunStoreError as exc:
            return _error(503, str(exc))
        return _json(
            202, record.brief(), headers=(("Location", f"{_API}/runs/{record.id}"),)
        )


def _handler(api: AgentApi) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = SOCKET_TIMEOUT_SECONDS
        # Buffer the response so headers and body leave in one segment; written
        # separately they trip Nagle's algorithm and every poll costs ~40 ms.
        wbufsize = 64 * 1024

        def version_string(self) -> str:
            return "chaosagent"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 — stdlib name
            # Probes and status polls are GETs; only what changes state is
            # worth a line at the default level.
            level = logging.DEBUG if getattr(self, "command", None) == "GET" else logging.INFO
            log.log(level, "%s %s", self.address_string(), format % args)

        def handle(self) -> None:
            # With TLS the handshake happens here, on this connection's own
            # thread and under its timeout — never in the accept loop, where
            # one client that connects and says nothing would stall every
            # other caller, the kubelet's probes included.
            if isinstance(self.connection, ssl.SSLSocket):
                try:
                    self.connection.do_handshake()
                except OSError as exc:  # ssl.SSLError and timeouts included
                    log.debug("TLS handshake with %s failed: %s", self.client_address[0], exc)
                    self.close_connection = True
                    return
            super().handle()

        def _reply(self, response: Response) -> None:
            self.send_response(response.status)
            self.send_header("Content-Type", response.content_type)
            self.send_header("Content-Length", str(len(response.body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for name, value in response.headers:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(response.body)

        def _refuse(self, status: int, message: str) -> None:
            # The body was not read, so the connection cannot be reused.
            self.close_connection = True
            self._reply(_error(status, message, headers=(("Connection", "close"),)))

        def _body(self) -> bytes | None:
            """The request body, or None once a refusal has been sent."""
            if self.headers.get("Transfer-Encoding"):
                self._refuse(411, "send a Content-Length; chunked bodies are not accepted")
                return None
            raw = self.headers.get("Content-Length")
            if raw is None:
                return b""
            try:
                length = int(raw)
            except ValueError:
                self._refuse(400, "invalid Content-Length")
                return None
            if length < 0:
                self._refuse(400, "invalid Content-Length")
                return None
            if length > MAX_BODY_BYTES:
                self._refuse(413, f"the request body exceeds {MAX_BODY_BYTES} bytes")
                return None
            return self.rfile.read(length)

        def _dispatch(self) -> None:
            body = self._body()
            if body is None:
                return
            try:
                response = api.handle(self.command, self.path, dict(self.headers.items()), body)
            except Exception:  # noqa: BLE001 — a handler bug must not kill the connection thread
                log.exception("unhandled error serving %s %s", self.command, self.path)
                response = _error(500, "internal error")
            self._reply(response)

        do_GET = _dispatch  # noqa: N815 — stdlib dispatch names
        do_POST = _dispatch  # noqa: N815
        do_PUT = _dispatch  # noqa: N815
        do_DELETE = _dispatch  # noqa: N815
        do_PATCH = _dispatch  # noqa: N815

    return Handler


class AgentHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "::1", "localhost")


def make_server(
    api: AgentApi,
    host: str,
    port: int,
    *,
    tls_cert: Path | None = None,
    tls_key: Path | None = None,
) -> AgentHTTPServer:
    """Bind the API. With a certificate and key the socket speaks TLS."""
    server = AgentHTTPServer((host, port), _handler(api))
    if tls_cert is not None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(certfile=str(tls_cert), keyfile=str(tls_key) if tls_key else None)
        # The handshake is deferred to the handler thread (Handler.handle):
        # done on connect it would run inside accept(), on the one serve loop.
        server.socket = context.wrap_socket(
            server.socket, server_side=True, do_handshake_on_connect=False
        )
    return server
