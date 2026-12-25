"""Multi-cloud targets: EKS / AKS / GKE / on-prem clusters and AWS / Azure /
GCP / on-prem VM groups, each bound to the kube context that reaches it."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from chaosagent.domain.targets import CredentialRef, Target

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def _target(**overrides: Any) -> Target:
    base: dict[str, Any] = {
        "id": "cluster",
        "name": "A cluster",
        "kind": "kubernetes",
        "environment": "staging",
        "provider": "gke",
        "allowed_namespaces": ["shop"],
        "credential": {"service_account": "agent-experimenter"},
    }
    base.update(overrides)
    return Target.model_validate(base)


# -- providers and cloud identities ---------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "provider"),
    [("kubernetes", p) for p in ("eks", "aks", "gke", "kind", "onprem", "unknown")]
    + [("vm_group", p) for p in ("aws", "azure", "gcp", "onprem", "unknown")],
)
def test_each_kind_accepts_its_providers(kind: str, provider: str) -> None:
    assert _target(kind=kind, provider=provider).provider == provider


@pytest.mark.parametrize(
    ("kind", "provider"), [("kubernetes", "aws"), ("vm_group", "eks"), ("kubernetes", "openstack")]
)
def test_a_provider_that_does_not_fit_the_kind_is_refused(kind: str, provider: str) -> None:
    with pytest.raises(ValidationError, match="is not valid for a"):
        _target(kind=kind, provider=provider)


def test_each_cloud_names_its_own_workload_identity() -> None:
    gke = _target(
        credential={
            "service_account": "agent-experimenter",
            "gcp_service_account": "chaosagent@my-project.iam.gserviceaccount.com",
        }
    )
    assert gke.credential.clouds == {"gcp"}
    aks = _target(
        provider="aks",
        credential={
            "service_account": "agent-experimenter",
            "azure_client_id": "6F1A3C2E-0B4D-4E5F-8A9B-1C2D3E4F5A6B",
        },
    )
    assert aks.credential.clouds == {"azure"}
    # A copy-paste mistake hands the wrong identity to the wrong cloud: refused.
    with pytest.raises(ValidationError, match="cannot carry a aws workload identity"):
        _target(
            credential={
                "service_account": "agent-experimenter",
                "iam_role_arn": "arn:aws:iam::123456789012:role/chaosagent",
            }
        )


@pytest.mark.parametrize(
    "credential",
    [
        {"gcp_service_account": "not-an-email"},
        {"gcp_service_account": "chaosagent@gmail.com"},
        {"azure_client_id": "not-a-uuid"},
    ],
)
def test_cloud_identities_are_references_not_keys(credential: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        CredentialRef(service_account="agent-experimenter", **credential)
