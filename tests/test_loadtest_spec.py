"""LoadTestSpec — the typed contract a load test is written in."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from chaosagent.loadtest import LoadProfile, LoadTestSpec, Staircase
from chaosagent.loadtest.spec import canonical_url


def _spec(**overrides: object) -> LoadTestSpec:
    base: dict[str, object] = {
        "title": "how many shoppers can the frontend hold",
        "target_id": "kind-local",
        "namespace": "boutique",
        "workload": {"kind": "deployment", "name": "frontend"},
        "journey": {"requests": [{"url": "http://frontend.boutique.svc/"}]},
        "profile": {
            "staircase": {
                "start_users": 10,
                "step_users": 10,
                "max_users": 30,
                "hold_seconds": 60,
                "ramp_seconds": 15,
            }
        },
        "slo": {"p95_ms": 500},
        "ttl_seconds": 600,
    }
    base.update(overrides)
    return LoadTestSpec.model_validate(base)


def test_staircase_expands_to_equal_steps_ending_on_the_ceiling() -> None:
    steps = Staircase(start_users=10, step_users=10, max_users=30).steps()
    assert [step.users for step in steps] == [10, 20, 30]


def test_staircase_off_the_step_grid_still_ends_on_the_ceiling() -> None:
    steps = Staircase(start_users=10, step_users=20, max_users=45).steps()
    assert [step.users for step in steps] == [10, 30, 45]


def test_staircase_ceiling_must_not_be_below_the_start() -> None:
    with pytest.raises(ValidationError, match="max_users"):
        Staircase(start_users=20, step_users=5, max_users=10)


def test_profile_takes_exactly_one_shape() -> None:
    with pytest.raises(ValidationError, match="exactly one"):
        LoadProfile.model_validate({})
    with pytest.raises(ValidationError, match="exactly one"):
        LoadProfile.model_validate(
            {
                "staircase": {"start_users": 1, "step_users": 1, "max_users": 2},
                "steps": [{"users": 5, "hold_seconds": 10}],
            }
        )


def test_profile_refuses_too_many_steps() -> None:
    with pytest.raises(ValidationError, match="at most 60 steps"):
        LoadProfile.model_validate(
            {"staircase": {"start_users": 1, "step_users": 1, "max_users": 100}}
        )


def test_an_enormous_staircase_is_refused_without_being_expanded() -> None:
    # A spec is untrusted input: this must be an immediate refusal, not a
    # billion-element list built just to be counted.
    with pytest.raises(ValidationError, match="at most 60 steps"):
        Staircase(start_users=1, step_users=1, max_users=1_000_000_000)


@pytest.mark.parametrize(
    ("start", "step", "ceiling"),
    [(10, 10, 30), (10, 20, 45), (5, 5, 5), (1, 1, 60), (3, 7, 59), (1, 100, 2)],
)
def test_staircase_step_count_matches_its_expansion(start: int, step: int, ceiling: int) -> None:
    staircase = Staircase(start_users=start, step_users=step, max_users=ceiling)
    assert staircase.step_count() == len(staircase.steps())


def test_windows_place_each_step_on_the_test_clock() -> None:
    profile = _spec().profile
    windows = profile.windows()
    assert [(w.ramp_start, w.hold_start, w.end) for w in windows] == [
        (0.0, 15.0, 75.0),
        (75.0, 90.0, 150.0),
        (150.0, 165.0, 225.0),
    ]
    assert [w.from_users for w in windows] == [0, 10, 20]
    assert profile.total_seconds == 225
    assert profile.peak_users == 30


def test_planned_users_interpolate_on_the_ramp_and_hold_after() -> None:
    second = _spec().profile.windows()[1]
    assert second.users_at(75.0) == 10
    assert second.users_at(82.5) == 15
    assert second.users_at(90.0) == 20
    assert second.users_at(140.0) == 20


def test_a_zero_length_ramp_is_a_jump() -> None:
    profile = LoadProfile.model_validate(
        {"steps": [{"users": 50, "hold_seconds": 30, "ramp_seconds": 0}]}
    )
    window = profile.windows()[0]
    assert window.users_at(0.0) == 50


def test_explicit_steps_may_go_down() -> None:
    spec = _spec(
        profile={
            "steps": [
                {"users": 40, "hold_seconds": 30, "ramp_seconds": 5},
                {"users": 10, "hold_seconds": 30, "ramp_seconds": 5},
            ]
        }
    )
    assert spec.profile.peak_users == 40
    assert spec.profile.windows()[1].users_at(37.5) == 25


def test_shape_is_what_the_policy_engine_judges() -> None:
    shape = _spec(parallelism=2).shape()
    assert (shape.peak_users, shape.duration_seconds, shape.parallelism) == (30, 225, 2)


def test_a_load_test_needs_a_stop_condition() -> None:
    with pytest.raises(ValidationError, match="stop condition"):
        _spec(slo=None)


def test_hypotheses_alone_are_a_stop_condition() -> None:
    spec = _spec(
        slo=None,
        hypotheses=[{"name": "up", "query": "up", "comparator": ">", "threshold": 0}],
    )
    assert spec.slo is None and len(spec.hypotheses) == 1


def test_an_slo_needs_at_least_one_bound() -> None:
    with pytest.raises(ValidationError, match="at least one of"):
        _spec(slo={})


def test_ttl_must_cover_the_whole_test() -> None:
    with pytest.raises(ValidationError, match="must cover the whole test"):
        _spec(ttl_seconds=300)


@pytest.mark.parametrize(
    "url",
    [
        "http://frontend/",
        "http://frontend:8080/cart",
        "http://frontend.boutique/",
        "http://frontend.boutique.svc:80/",
        "https://frontend.boutique.svc.cluster.local/",
        "http://FRONTEND.boutique.svc/",
    ],
)
def test_urls_inside_the_namespace_are_accepted(url: str) -> None:
    assert _spec(journey={"requests": [{"url": url}]}).journey.requests[0].url == url


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/",
        "http://frontend.payments.svc/",
        "http://frontend.payments.svc.cluster.local/",
        "http://kubernetes.default.svc/",
        "http://169.254.169.254/latest/meta-data/",
        "http://2130706433/",
        "http://localhost/",
        "http://frontend.boutique.svc.evil.example/",
        "http://user:pw@frontend/",
        "http://frontend:99999/",
        "ftp://frontend/",
        "file:///etc/passwd",
        "frontend/",
        "http:///nohost",
    ],
)
def test_urls_outside_the_namespace_are_refused(url: str) -> None:
    with pytest.raises(ValidationError):
        _spec(journey={"requests": [{"url": url}]})


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://frontend/", "http://frontend.boutique.svc/"),
        ("http://frontend:8080/cart?id=1", "http://frontend.boutique.svc:8080/cart?id=1"),
        ("https://frontend.boutique/", "https://frontend.boutique.svc/"),
        ("http://frontend.boutique.svc/x", "http://frontend.boutique.svc/x"),
        (
            "http://frontend.boutique.svc.cluster.local:80/",
            "http://frontend.boutique.svc.cluster.local:80/",
        ),
        # A bare name that is not a Service must not fall through the resolver's
        # search path to something outside the namespace.
        ("http://metadata/computeMetadata/v1/", "http://metadata.boutique.svc/computeMetadata/v1/"),
    ],
)
def test_k6_is_always_handed_a_namespace_qualified_host(url: str, expected: str) -> None:
    assert canonical_url(url, "boutique") == expected


def test_namespace_must_be_a_dns_label() -> None:
    # It is interpolated into PromQL and compared against request hosts.
    with pytest.raises(ValidationError, match="DNS label"):
        _spec(namespace='boutique"} or up{x="')


def test_request_names_default_to_their_position_and_must_be_unique() -> None:
    spec = _spec(
        journey={
            "requests": [
                {"url": "http://frontend/"},
                {"name": "cart", "url": "http://frontend/cart"},
            ]
        }
    )
    assert spec.journey.request_names() == ("r0", "cart")
    with pytest.raises(ValidationError, match="unique"):
        _spec(
            journey={
                "requests": [
                    {"name": "a", "url": "http://frontend/"},
                    {"name": "a", "url": "http://frontend/cart"},
                ]
            }
        )


def test_request_names_are_metric_label_safe() -> None:
    with pytest.raises(ValidationError, match="metric label"):
        _spec(journey={"requests": [{"name": 'x"} or up', "url": "http://frontend/"}]})


def test_headers_cannot_smuggle_a_second_header() -> None:
    with pytest.raises(ValidationError, match="line breaks"):
        _spec(
            journey={
                "requests": [{"url": "http://frontend/", "headers": {"X-A": "1\r\nX-B: 2"}}]
            }
        )
    with pytest.raises(ValidationError, match="HTTP token"):
        _spec(journey={"requests": [{"url": "http://frontend/", "headers": {"X A": "1"}}]})


def test_expected_statuses_must_be_http_status_codes() -> None:
    with pytest.raises(ValidationError, match="not an HTTP status code"):
        _spec(journey={"requests": [{"url": "http://frontend/", "expected_statuses": [42]}]})


def test_parallelism_is_bounded_on_the_spec() -> None:
    with pytest.raises(ValidationError):
        _spec(parallelism=11)


def test_more_runner_pods_than_users_is_refused() -> None:
    # k6 splits the users across the runners; one left with none exits at once.
    profile = {"steps": [{"users": 2, "hold_seconds": 30}]}
    with pytest.raises(ValidationError, match="runner pod needs at least one user"):
        _spec(profile=profile, parallelism=3)
    assert _spec(profile=profile, parallelism=2).parallelism == 2


def test_unknown_fields_are_refused() -> None:
    with pytest.raises(ValidationError):
        _spec(script="export default function () {}")
