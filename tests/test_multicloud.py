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
