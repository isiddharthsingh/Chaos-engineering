"""Which credentials a chaosagent process uses — one rule for CLI and pod."""

from __future__ import annotations

from pathlib import Path

import pytest

from chaosagent.execute import kubeconfig


@pytest.fixture
def in_pod(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    token = tmp_path / "token"
    token.write_text("jwt")
    monkeypatch.setattr(kubeconfig, "SERVICE_ACCOUNT_TOKEN_PATH", token)
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.96.0.1")
    monkeypatch.delenv("KUBECONFIG", raising=False)


def test_a_pod_with_a_mounted_token_uses_in_cluster_credentials(in_pod: None) -> None:
    assert kubeconfig.running_in_cluster()
    assert kubeconfig.use_in_cluster_config(None, None)


def test_outside_a_pod_the_kubeconfig_is_used(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(kubeconfig, "SERVICE_ACCOUNT_TOKEN_PATH", tmp_path / "absent")
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.96.0.1")
    monkeypatch.delenv("KUBECONFIG", raising=False)
    assert not kubeconfig.running_in_cluster()
    assert not kubeconfig.use_in_cluster_config(None, None)


def test_a_token_without_the_service_env_is_not_in_cluster(
    in_pod: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST")
    assert not kubeconfig.running_in_cluster()


@pytest.mark.parametrize(
    ("path", "context"), [("/tmp/kubeconfig", None), (None, "kind-chaosagent")]
)
def test_an_explicit_kubeconfig_or_context_wins_inside_a_pod(
    in_pod: None, path: str | None, context: str | None
) -> None:
    # An operator can still point a pod-hosted agent at another cluster.
    assert not kubeconfig.use_in_cluster_config(path, context)


def test_the_kubeconfig_env_var_wins_inside_a_pod(
    in_pod: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KUBECONFIG", "/etc/chaosagent/kubeconfig")
    assert not kubeconfig.use_in_cluster_config(None, None)
