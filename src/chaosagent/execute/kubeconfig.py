"""How this process authenticates to the API server — decided in one place.

The CLI runs from an operator's machine with a kubeconfig; the in-cluster agent
(``chaosagent serve``) runs in a pod with a mounted ServiceAccount token. Both
build their clients here, so every executor and probe follows the same rule and
the tier impersonation works identically in either mode.

The ``kubernetes`` client lives in the optional ``agent`` extra and is imported
lazily, like everywhere else in ``chaosagent.execute``.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

#: Where the kubelet mounts a pod's ServiceAccount token.
SERVICE_ACCOUNT_TOKEN_PATH = Path("/var/run/secrets/kubernetes.io/serviceaccount/token")


def running_in_cluster() -> bool:
    """True inside a pod that can use its mounted ServiceAccount credentials."""
    return bool(os.environ.get("KUBERNETES_SERVICE_HOST")) and SERVICE_ACCOUNT_TOKEN_PATH.exists()


def use_in_cluster_config(kubeconfig: str | None, context: str | None) -> bool:
    """In-cluster credentials are the default only when nothing asks for a
    kubeconfig: an explicit path, an explicit context, or ``$KUBECONFIG`` all
    win, so an operator can still point a pod-hosted agent somewhere else."""
    if kubeconfig is not None or context is not None or os.environ.get("KUBECONFIG"):
        return False
    return running_in_cluster()


def load_configuration(*, kubeconfig: str | None = None, context: str | None = None) -> Any:
    """A ``kubernetes.client.Configuration`` for this process."""
    from kubernetes import client, config

    configuration = client.Configuration()
    if use_in_cluster_config(kubeconfig, context):
        config.load_incluster_config(client_configuration=configuration)
    else:
        config.load_kube_config(
            config_file=kubeconfig, context=context, client_configuration=configuration
        )
    return configuration


def build_api_client(
    *,
    kubeconfig: str | None = None,
    context: str | None = None,
    impersonate: str | None = None,
) -> Any:
    """An ``ApiClient``, optionally impersonating a capability-tier identity.

    Impersonation is what makes the tiered RBAC bind for real: the caller's own
    identity only needs the ``impersonate`` verb on that one ServiceAccount.
    """
    from kubernetes import client

    api_client = client.ApiClient(load_configuration(kubeconfig=kubeconfig, context=context))
    if impersonate:
        api_client.set_default_header("Impersonate-User", impersonate)
    return api_client
