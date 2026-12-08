"""Load-test specification — one capacity question, fully declared up front.

"How many users can this workload hold before it has to scale?" is answered by
ramping simulated users against it in steps and watching, on every tick, the
replica count, the client-side SLO, and any extra steady-state hypotheses.

Like :class:`~chaosagent.experiment.spec.ExperimentSpec` this is both the
``--spec`` file format and the planner's output contract, so the LLM path and
the LLM-free path feed the lifecycle the exact same typed object. The LLM never
writes a load script: it fills in this model, and a fixed, reviewed k6 script
(``scenario.js``) interprets it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import SplitResult, urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from chaosagent.domain.actions import LoadShape, WorkloadRef
from chaosagent.domain.targets import _SLUG_RE
from chaosagent.observe.hypothesis import SteadyStateHypothesis

#: Upper bounds that keep the scenario handed to k6 small and its metrics
#: (one series set per step and per request name) bounded.
MAX_STEPS = 60
MAX_REQUESTS = 20

# A Kubernetes Service name is an RFC 1035 label: it starts with a letter.
# Requiring that also rules out numeric hosts such as "2130706433".
_SERVICE_RE = re.compile(r"\A[a-z]([a-z0-9-]{0,61}[a-z0-9])?\Z")
_REQUEST_NAME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,39}\Z")
# Header names are HTTP tokens; values must not smuggle a second header.
_HEADER_NAME_RE = re.compile(r"\A[A-Za-z0-9!#$%&'*+.^_`|~-]+\Z")


class HttpRequest(BaseModel):
    """One HTTP call in the journey a simulated user repeats."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    #: Short label for this request in the metrics (defaults to ``r<index>``).
    name: str | None = None
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"] = "GET"
    #: Must address a Service in the spec's own namespace (validated on the
    #: spec, which knows the namespace).
    url: str = Field(min_length=1)
    headers: dict[str, str] = Field(default_factory=dict)
    body: str | None = None
    #: Status codes that count as success. Empty means any 2xx or 3xx.
    expected_statuses: tuple[int, ...] = ()
    #: Pause after this request, before the next one in the journey.
    think_seconds: float = Field(default=0.0, ge=0.0, le=300.0)
    timeout_seconds: float = Field(default=30.0, gt=0.0, le=120.0)

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str | None) -> str | None:
        if value is not None and not _REQUEST_NAME_RE.match(value):
            raise ValueError(
                f"request name {value!r} must be 1-40 characters of letters, digits, "
                "'_', '.' or '-' (it becomes a metric label)"
            )
        return value

    @field_validator("headers")
    @classmethod
    def _valid_headers(cls, value: dict[str, str]) -> dict[str, str]:
        for header, content in value.items():
            if not _HEADER_NAME_RE.match(header):
                raise ValueError(f"header name {header!r} is not a valid HTTP token")
            if "\r" in content or "\n" in content:
                raise ValueError(f"header {header!r} must not contain line breaks")
        return value

    @field_validator("expected_statuses")
    @classmethod
    def _valid_statuses(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        for status in value:
            if not 100 <= status <= 599:
                raise ValueError(f"expected status {status} is not an HTTP status code")
        return value


class UserJourney(BaseModel):
    """What one simulated user does, over and over, for the whole test."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    requests: tuple[HttpRequest, ...] = Field(min_length=1, max_length=MAX_REQUESTS)
    #: Pause at the end of each pass through the journey. With it, "N users"
    #: means N people clicking around; at 0 each user sends as fast as it can.
    think_time_seconds: float = Field(default=1.0, ge=0.0, le=300.0)

    def request_names(self) -> tuple[str, ...]:
        """The metric label of each request (explicit name, else ``r<index>``)."""
        return tuple(
            request.name or f"r{index}" for index, request in enumerate(self.requests)
        )

    @model_validator(mode="after")
    def _unique_names(self) -> UserJourney:
        names = self.request_names()
        if len(names) != len(set(names)):
            raise ValueError("request names must be unique within a journey")
        return self


class LoadStep(BaseModel):
    """Ramp to ``users`` over ``ramp_seconds``, then hold there."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    users: int = Field(ge=1)
    hold_seconds: int = Field(gt=0)
    ramp_seconds: int = Field(default=15, ge=0)


class Staircase(BaseModel):
    """Shorthand for the classic breakpoint test: equal steps up to a ceiling."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    start_users: int = Field(ge=1)
    step_users: int = Field(ge=1)
    max_users: int = Field(ge=1)
    hold_seconds: int = Field(default=60, gt=0)
    ramp_seconds: int = Field(default=15, ge=0)

    @model_validator(mode="after")
    def _bounded_shape(self) -> Staircase:
        if self.max_users < self.start_users:
            raise ValueError(
                f"max_users ({self.max_users}) must be at least start_users "
                f"({self.start_users})"
            )
        # Counted, never expanded, to refuse: a spec is untrusted input and
        # `max_users: 1000000000` must not allocate a billion steps to be told no.
        count = self.step_count()
        if count > MAX_STEPS:
            raise ValueError(
                f"a load profile may have at most {MAX_STEPS} steps (this staircase "
                f"has {count}); use a larger step_users"
            )
        return self

    def step_count(self) -> int:
        """How many steps :meth:`steps` yields, without building them."""
        span = self.max_users - self.start_users
        # Off the step grid, the declared ceiling is one more step.
        return span // self.step_users + 1 + (1 if span % self.step_users else 0)

    def steps(self) -> tuple[LoadStep, ...]:
        levels = list(range(self.start_users, self.max_users + 1, self.step_users))
        if levels[-1] != self.max_users:
            # Always finish on the declared ceiling, even off the step grid.
            levels.append(self.max_users)
        return tuple(
            LoadStep(users=users, hold_seconds=self.hold_seconds, ramp_seconds=self.ramp_seconds)
            for users in levels
        )


@dataclass(frozen=True)
class StepWindow:
    """Where one step sits on the test's own clock (seconds since load start)."""

    index: int
    users: int
    #: Users at the instant the ramp begins (the previous step's level, or 0).
    from_users: int
    ramp_start: float
    hold_start: float
    end: float

    def users_at(self, elapsed: float) -> int:
        """Planned users at ``elapsed`` (linear during the ramp)."""
        if elapsed >= self.hold_start or self.hold_start <= self.ramp_start:
            return self.users
        fraction = (elapsed - self.ramp_start) / (self.hold_start - self.ramp_start)
        return round(self.from_users + (self.users - self.from_users) * max(0.0, fraction))


class LoadProfile(BaseModel):
    """How the number of simulated users changes over the test.

    Give exactly one of ``staircase`` (the breakpoint shorthand) or explicit
    ``steps`` — a spike is one tall step with a short ramp, a soak is one long
    step, and steps may go down as well as up.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    staircase: Staircase | None = None
    steps: tuple[LoadStep, ...] = ()

    @model_validator(mode="after")
    def _exactly_one_shape(self) -> LoadProfile:
        if (self.staircase is None) == (not self.steps):
            raise ValueError("a load profile takes exactly one of 'staircase' or 'steps'")
        count = len(self.expanded())
        if count > MAX_STEPS:
            raise ValueError(f"a load profile may have at most {MAX_STEPS} steps (got {count})")
        return self

    def expanded(self) -> tuple[LoadStep, ...]:
        """The concrete steps, whichever way the profile was written."""
        return self.staircase.steps() if self.staircase is not None else self.steps

    def windows(self) -> tuple[StepWindow, ...]:
        windows: list[StepWindow] = []
        cursor = 0.0
        previous = 0
        for index, step in enumerate(self.expanded()):
            hold_start = cursor + step.ramp_seconds
            end = hold_start + step.hold_seconds
            windows.append(
                StepWindow(
                    index=index,
                    users=step.users,
                    from_users=previous,
                    ramp_start=cursor,
                    hold_start=hold_start,
                    end=end,
                )
            )
            cursor = end
            previous = step.users
        return tuple(windows)

    @property
    def total_seconds(self) -> int:
        return sum(step.ramp_seconds + step.hold_seconds for step in self.expanded())

    @property
    def peak_users(self) -> int:
        return max(step.users for step in self.expanded())


class LoadSlo(BaseModel):
    """The client-side service level, measured by the load generator itself.

    It needs no instrumentation in the workload: k6 times its own requests. The
    same numbers are enforced twice — by k6 (it stops itself when they break,
    even if the agent is gone) and by the lifecycle on every tick.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    #: 95th-percentile response time must stay at or below this.
    p95_ms: float | None = Field(default=None, gt=0.0)
    #: Fraction of failed requests must stay at or below this.
    max_error_rate: float | None = Field(default=None, ge=0.0, lt=1.0)
    #: The lifecycle declares a breach after this many breaching ticks in a row.
    consecutive_breaches: int = Field(default=2, ge=1)

    @model_validator(mode="after")
    def _at_least_one_bound(self) -> LoadSlo:
        if self.p95_ms is None and self.max_error_rate is None:
            raise ValueError("an SLO needs at least one of p95_ms or max_error_rate")
        return self


def _service_host(url: str, namespace: str) -> tuple[SplitResult, str, list[str]]:
    """Split ``url`` and return (parts, service label, remaining host labels),
    refusing any URL that does not address a Service in ``namespace``.

    The load generator runs inside the cluster with whatever network reach its
    namespace has; confining it to in-namespace Services keeps a load test from
    being pointed at another team's workload or anything outside the cluster.
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ValueError(f"request URL {url!r} must use http or https")
    if parts.username is not None or parts.password is not None:
        raise ValueError(f"request URL {url!r} must not carry credentials")
    try:
        parts.port  # noqa: B018 — parsing the port is what validates it
    except ValueError as exc:
        raise ValueError(f"request URL {url!r} has an invalid port") from exc
    host = (parts.hostname or "").lower()
    labels = host.split(".")
    service = labels[0]
    suffix = labels[1:]
    allowed_suffixes: tuple[list[str], ...] = (
        [],
        [namespace],
        [namespace, "svc"],
        [namespace, "svc", "cluster", "local"],
    )
    if (
        not _SERVICE_RE.match(service)
        or suffix not in allowed_suffixes
        # Never a Service: inside the runner pod it is the load generator itself.
        or (service == "localhost" and not suffix)
    ):
        raise ValueError(
            f"request URL {url!r} must address a Service in namespace {namespace!r} "
            f"(for example http://<service>.{namespace}.svc:<port>/path); "
            "other namespaces and external hosts are refused"
        )
    return parts, service, suffix


def canonical_url(url: str, namespace: str) -> str:
    """``url`` with its host spelled ``<service>.<namespace>.svc``.

    A bare ``http://frontend/`` is the natural way to write an in-namespace
    URL, but a single-label name is only *probably* that Service: when no such
    Service exists the resolver walks on through the node's own search domains
    (on GKE a bare ``metadata`` reaches the metadata server). What k6 is handed
    is therefore always the namespace-qualified name, which resolves to the
    Service or to nothing.
    """
    parts, service, suffix = _service_host(url, namespace)
    if len(suffix) >= 2:
        return url
    host = f"{service}.{namespace}.svc"
    if parts.port is not None:
        host = f"{host}:{parts.port}"
    return urlunsplit(parts._replace(netloc=host))


class LoadTestSpec(BaseModel):
    """Everything the load-test lifecycle needs to answer one capacity question."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str = Field(min_length=1)
    target_id: str = Field(min_length=1)
    #: The single namespace the load runs in and is confined to.
    namespace: str = Field(min_length=1)
    #: The workload whose replica count is watched for autoscaling.
    workload: WorkloadRef
    journey: UserJourney
    profile: LoadProfile
    #: Client-side SLO; breaking it stops the test and marks the breaking point.
    slo: LoadSlo | None = None
    #: Extra PromQL conditions that must hold before and during the load.
    hypotheses: tuple[SteadyStateHypothesis, ...] = ()
    #: Stop as soon as the workload scales up (the answer is then "it needed to
    #: scale at N users"). Off by default: the test carries on to show whether
    #: autoscaling keeps the SLO.
    stop_on_autoscale: bool = False
    #: Number of k6 runner pods sharing the simulated users.
    parallelism: int = Field(default=1, ge=1, le=10)
    #: Bound lifetime of the whole action; also the permission-gate binding TTL.
    ttl_seconds: int = Field(gt=0)
    observe_interval_seconds: float = Field(default=5.0, gt=0)
    #: How long the hypotheses must hold, with no load, before the test starts.
    baseline_seconds: int = Field(default=15, ge=0)
    #: How long to keep watching after the load stops (scale-down, recovery).
    recovery_seconds: int = Field(default=30, ge=0)
    #: How long the load generator may take to start before the run gives up.
    start_timeout_seconds: int = Field(default=120, gt=0, le=600)

    @field_validator("namespace")
    @classmethod
    def _valid_namespace(cls, value: str) -> str:
        # Interpolated into PromQL label matchers and compared against request
        # hosts: reject anything that is not a DNS label at the boundary.
        if not _SLUG_RE.match(value):
            raise ValueError(
                f"namespace {value!r} must be a DNS label (lowercase alphanumeric and '-')"
            )
        return value

    @model_validator(mode="after")
    def _validate_shape(self) -> LoadTestSpec:
        if self.slo is None and not self.hypotheses:
            # Load with nothing watching it has no automatic stop short of the
            # end of the profile. Every load test must declare what "too much"
            # looks like.
            raise ValueError(
                "a load test needs a stop condition: declare 'slo', 'hypotheses', or both"
            )
        names = [hypothesis.name for hypothesis in self.hypotheses]
        if len(names) != len(set(names)):
            raise ValueError("hypothesis names must be unique within a load test")
        for request in self.journey.requests:
            _service_host(request.url, self.namespace)
        if self.parallelism > self.profile.peak_users:
            # k6 splits the users across the runner pods; a pod whose share is
            # zero has no work, exits at once, and reads as the test stopping.
            raise ValueError(
                f"parallelism ({self.parallelism}) is more than the profile's peak of "
                f"{self.profile.peak_users} simulated users; a runner pod needs at "
                "least one user to run"
            )
        needed = (
            self.baseline_seconds
            + self.start_timeout_seconds
            + self.profile.total_seconds
            + self.observe_interval_seconds
        )
        if self.ttl_seconds < needed:
            raise ValueError(
                f"ttl_seconds ({self.ttl_seconds}) must cover the whole test: "
                f"baseline {self.baseline_seconds}s + start timeout "
                f"{self.start_timeout_seconds}s + load {self.profile.total_seconds}s + "
                f"one observe interval = {needed:g}s"
            )
        return self

    def shape(self) -> LoadShape:
        """What the policy engine judges: peak users, duration, generator pods."""
        return LoadShape(
            peak_users=self.profile.peak_users,
            duration_seconds=self.profile.total_seconds,
            parallelism=self.parallelism,
        )
