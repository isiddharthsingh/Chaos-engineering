"""Target inventory models — clusters, cloud accounts, and VM groups."""

from __future__ import annotations

import re

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

from chaosagent.domain.enums import EnvironmentTier, TargetKind

# \Z (not $) anchors the true end of string; $ would also match just before a
# trailing newline, letting "payments\n" through as a valid DNS label.
_SLUG_RE = re.compile(r"\A[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\Z")

#: The providers each target kind may name. "unknown" stays valid everywhere:
#: it is the default, and what ``PROVIDER_FROM_RECORD`` falls back to.
PROVIDERS: dict[TargetKind, tuple[str, ...]] = {
    TargetKind.KUBERNETES: ("eks", "aks", "gke", "kind", "onprem", "unknown"),
    TargetKind.VM_GROUP: ("aws", "azure", "gcp", "onprem", "unknown"),
    TargetKind.CLOUD_ACCOUNT: ("aws", "azure", "gcp", "unknown"),
}

#: Validation context for a target some earlier version wrote: a registry file,
#: or an older agent's description of itself. The provider used to be free text,
#: so one that does not fit is read as "unknown" instead of refusing the record.
PROVIDER_FROM_RECORD = {"provider_from_record": True}

#: provider -> the cloud whose workload identity it uses.
_CLOUD_OF: dict[str, str] = {
    "eks": "aws",
    "aws": "aws",
    "aks": "azure",
    "azure": "azure",
    "gke": "gcp",
    "gcp": "gcp",
}

_GCP_SERVICE_ACCOUNT_RE = re.compile(
    r"\A[a-z][a-z0-9-]{4,28}[a-z0-9]@[a-z][a-z0-9-]{4,28}[a-z0-9]\.iam\.gserviceaccount\.com\Z"
)
_UUID_RE = re.compile(
    r"\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z", re.IGNORECASE
)


class CredentialRef(BaseModel):
    """A *reference* to a credential — never the secret itself.

    Points at where the executor should obtain scoped access at run time
    (a Kubernetes ServiceAccount, an IRSA role ARN, a secret-store path). Keeping
    only references in the registry means the inventory can be persisted to disk
    or a database without ever holding a live secret.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    #: Capability tier this credential grants, e.g. "agent-observer" or
    #: "agent-experimenter". Mirrors the tiered ServiceAccounts in config/rbac.
    service_account: str = Field(min_length=1)
    #: AWS: the IAM role assumed per pod (IRSA / EKS Pod Identity).
    iam_role_arn: str | None = None
    #: GCP: the Google service account bound by GKE Workload Identity.
    gcp_service_account: str | None = None
    #: Azure: the managed identity's client ID used by AKS Workload Identity.
    azure_client_id: str | None = None
    #: Optional path in an external secret store; resolved at execution time.
    secret_store_path: str | None = None

    @field_validator("iam_role_arn")
    @classmethod
    def _no_inline_secret(cls, value: str | None) -> str | None:
        # Cheap guard against someone stuffing an actual key into the ARN slot.
        if value and value.lower().startswith(("akia", "asia")):
            raise ValueError("iam_role_arn looks like an access key, not a role ARN")
        return value

    @field_validator("gcp_service_account")
    @classmethod
    def _valid_gcp_service_account(cls, value: str | None) -> str | None:
        if value is not None and not _GCP_SERVICE_ACCOUNT_RE.match(value):
            raise ValueError(
                f"gcp_service_account {value!r} must be a service account email "
                "(<name>@<project>.iam.gserviceaccount.com), not a key"
            )
        return value

    @field_validator("azure_client_id")
    @classmethod
    def _valid_azure_client_id(cls, value: str | None) -> str | None:
        if value is not None and not _UUID_RE.match(value):
            raise ValueError(
                f"azure_client_id {value!r} must be a managed identity client ID (a UUID)"
            )
        return value

    @property
    def clouds(self) -> set[str]:
        """The clouds whose workload identity this reference names."""
        named = {
            "aws": self.iam_role_arn,
            "gcp": self.gcp_service_account,
            "azure": self.azure_client_id,
        }
        return {cloud for cloud, value in named.items() if value}


class Target(BaseModel):
    """A registered piece of infrastructure an agent may act against.

    The environment tier and scope labels on the target are the first hard
    boundary: the policy engine reads them before any action is allowed.
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(description="Stable slug, DNS-label form.")
    name: str = Field(min_length=1)
    kind: TargetKind
    environment: EnvironmentTier
    provider: str = Field(
        default="unknown",
        description=(
            "kubernetes: eks | aks | gke | kind | onprem; "
            "vm_group: aws | azure | gcp | onprem; cloud_account: aws | azure | gcp"
        ),
    )
    #: The kubeconfig context that reaches this target's cluster — for a VM
    #: group, the cluster holding its PhysicalMachine objects. With it set, the
    #: CLI uses it whenever this target is named, and refuses a ``--context``
    #: that disagrees, so a run can never land on a cluster other than the one
    #: registered with this target's tier and scope.
    kube_context: str | None = Field(default=None, min_length=1)
    #: The namespaces the agent is scoped to: for a Kubernetes target where its
    #: workloads run, for a VM group where its PhysicalMachine objects are
    #: registered. Empty means "not yet scoped" — chaos actions are refused
    #: until a scope is set.
    allowed_namespaces: list[str] = Field(default_factory=list)
    #: Free-form labels used by policy/scoping (e.g. team, cost-center).
    labels: dict[str, str] = Field(default_factory=dict)
    credential: CredentialRef

    @field_validator("id")
    @classmethod
    def _valid_slug(cls, value: str) -> str:
        if not _SLUG_RE.match(value):
            raise ValueError(
                f"target id {value!r} must be a DNS label (lowercase alphanumeric and '-')"
            )
        return value

    @field_validator("allowed_namespaces")
    @classmethod
    def _valid_namespaces(cls, value: list[str]) -> list[str]:
        for ns in value:
            if not _SLUG_RE.match(ns):
                raise ValueError(f"namespace {ns!r} is not a valid DNS label")
        return value

    @model_validator(mode="after")
    def _provider_fits_kind(self, info: ValidationInfo) -> Target:
        allowed = PROVIDERS[self.kind]
        cloud = _CLOUD_OF.get(self.provider)
        foreign = sorted(self.credential.clouds - {cloud}) if cloud else []
        if (info.context or {}).get("provider_from_record"):
            if self.provider not in allowed or foreign:
                self.provider = "unknown"
            return self
        if self.provider not in allowed:
            raise ValueError(
                f"provider {self.provider!r} is not valid for a {self.kind.value} target; "
                f"use one of: {', '.join(allowed)}"
            )
        if foreign:
            # An EKS target holding a GKE service account is a copy-paste
            # mistake, and it would hand the wrong identity to the wrong cloud.
            raise ValueError(
                f"a {self.provider} target cannot carry a {', '.join(foreign)} "
                "workload identity in its credential"
            )
        return self

    @property
    def is_chaos_capable(self) -> bool:
        """Whether this target may host destructive experiments at all.

        prod is never chaos-capable through an autonomous credential; a scoped,
        time-boxed human escalation is required (Phase 4). A Kubernetes target
        or VM group with no namespace scope is also not chaos-capable yet.
        """
        if not self.environment.is_autonomous:
            return False
        unscoped = self.kind.is_namespaced and not self.allowed_namespaces
        return not unscoped
