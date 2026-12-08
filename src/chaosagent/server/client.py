"""Client for an installed agent's HTTP API (what ``chaosagent agent`` uses)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx

from chaosagent.clock import Clock, SystemClock
from chaosagent.server.runs import RunKind

_TERMINAL = frozenset({"finished", "aborted", "interrupted", "error"})
#: Failed status polls in a row that :meth:`AgentClient.wait` rides out. A
#: port-forward or an ingress blips for seconds; a run lasts minutes, and it
#: carries on in the agent whether or not anyone is watching.
MAX_POLL_FAILURES = 5


class AgentClientError(RuntimeError):
    """The agent refused the request or could not be reached."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class AgentClient:
    """Talks to one agent. ``verify`` is passed to httpx: True, or a CA bundle
    path for an agent serving TLS with a private certificate."""

    def __init__(
        self,
        base_url: str,
        token: str | None = None,
        *,
        timeout_seconds: float = 30.0,
        verify: bool | str = True,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers=headers,
            timeout=timeout_seconds,
            verify=verify,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> AgentClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise AgentClientError(
                f"could not reach the agent at {self._http.base_url}: {exc}"
            ) from exc
        if response.status_code >= 400:
            try:
                reason = str(response.json().get("error", response.text))
            except ValueError:
                reason = response.text.strip() or response.reason_phrase
            raise AgentClientError(
                f"agent answered {response.status_code}: {reason}", status=response.status_code
            )
        return response

    def _json(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        payload = self._call(method, path, **kwargs).json()
        if not isinstance(payload, dict):
            raise AgentClientError(f"unexpected response from {path}")
        return payload

    def info(self) -> dict[str, Any]:
        return self._json("GET", "/api/v1/info")

    def submit(
        self, kind: RunKind | str, spec: dict[str, Any], *, dry_run: bool = False
    ) -> dict[str, Any]:
        body = {"kind": str(kind), "spec": spec, "dry_run": dry_run}
        return self._json("POST", "/api/v1/runs", json=body)

    def get(self, run_id: str) -> dict[str, Any]:
        return self._json("GET", f"/api/v1/runs/{run_id}")

    def list(self, *, limit: int = 20) -> list[dict[str, Any]]:
        runs = self._json("GET", "/api/v1/runs", params={"limit": limit}).get("runs", [])
        return [run for run in runs if isinstance(run, dict)]

    def abort(self, run_id: str) -> dict[str, Any]:
        return self._json("POST", f"/api/v1/runs/{run_id}/abort")

    def wait(
        self,
        run_id: str,
        *,
        clock: Clock | None = None,
        poll_seconds: float = 2.0,
        on_status: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Poll until the run reaches a terminal status and return its record.
        ``on_status`` is called once for each status the run passes through.
        A poll that fails in transit (unreachable, or a 5xx from something in
        between) is retried up to :data:`MAX_POLL_FAILURES` times in a row."""
        clock = clock or SystemClock()
        seen: str | None = None
        failures = 0
        while True:
            try:
                record = self.get(run_id)
            except AgentClientError as exc:
                # A 4xx is the agent's answer (no such run, a bad token):
                # asking again cannot change it.
                if exc.status is not None and exc.status < 500:
                    raise
                failures += 1
                if failures > MAX_POLL_FAILURES:
                    raise AgentClientError(
                        f"lost contact with the agent while waiting for run {run_id} "
                        f"({exc}); the run carries on in the agent — see it with "
                        f"`chaosagent agent show {run_id}`",
                        status=exc.status,
                    ) from exc
                clock.sleep(poll_seconds)
                continue
            failures = 0
            status = str(record.get("status"))
            if status != seen:
                seen = status
                if on_status is not None:
                    on_status(status)
            if status in _TERMINAL:
                return record
            clock.sleep(poll_seconds)
