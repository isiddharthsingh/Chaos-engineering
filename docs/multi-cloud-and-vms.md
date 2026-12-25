# Clusters on any cloud, and VMs

chaosagent runs the same guardrails everywhere. A Kubernetes cluster on EKS,
AKS, GKE or your own hardware is used exactly like the local kind rig. A group
of VMs on AWS, Azure, GCP or on-prem is driven through Chaos Mesh as well, so a
VM fault takes the same path as a pod fault:

```
spec -> registry (tier, scope, kube context) -> policy engine -> permission gate
     -> Kyverno server-side dry-run -> Chaos Mesh CR -> observe loop -> auto-abort
```

The only difference is the kind of CR. A Kubernetes target gets a pod fault
(`PodChaos`, `StressChaos`, ...). A VM group gets a `PhysicalMachineChaos`,
which the Chaos Mesh controller carries out by calling
[chaosd](https://chaos-mesh.org/docs/chaosd-overview/) on each selected
machine over mTLS. There is no SSH, and no code in this repository calls a
cloud API.

## Clusters on EKS, AKS, GKE and on-prem

Everything chaosagent drives (Chaos Mesh, Kyverno, k6, Prometheus) runs inside
the cluster. Any conformant cluster works the same way.

**1. Get a kubeconfig context for the cluster.**

| Cloud | Command | Context name it writes |
|---|---|---|
| EKS | `aws eks update-kubeconfig --name staging --region us-east-1` | `arn:aws:eks:us-east-1:<account>:cluster/staging` |
| AKS | `az aks get-credentials -g rg -n staging` | `staging` |
| GKE | `gcloud container clusters get-credentials staging --region us-central1` | `gke_<project>_us-central1_staging` |

**2. Install the prerequisites.** These are Kyverno, Chaos Mesh, the RBAC
tiers, the policy bundle, and the opt-in label on the namespaces you name. One
script does it on every provider:

```bash
scripts/install-cluster.sh --context <context> --provider eks|aks|gke|onprem \
    --namespace shop [--namespace checkout] [--with-k6]
```

Kubernetes 1.30 or newer is required. The script runs three Kyverno admission
pods, so one of them restarting does not hold up the cluster
(`--kyverno-replicas` changes that). The core limits are also built into the
API server, so they hold even if Kyverno goes down altogether.

You can run the script again, for example to add a namespace. It leaves a Chaos
Mesh that is already installed, and a Kyverno of another version, as they are.

**Upgrading chaosagent on a cluster that already has it:** run the script again
for every namespace you use, or re-apply `config/rbac/02-experimenter-role.yaml`
there (with the Helm chart, `helm upgrade`). The check for a running experiment
now lists `physicalmachinechaos` too. With the older Role that read is
forbidden, so every run is refused and `chaosagent sweep` stops early.

The provider only decides where Chaos Mesh's daemon finds the container
runtime. EKS (AL2023 and Bottlerocket), AKS and GKE all use containerd at
`/run/containerd/containerd.sock`. For other runtimes, pass `--socket-path`
(k3s: `/run/k3s/containerd/containerd.sock`).

**3. Register the cluster as a target**, with the context that reaches it:

```json
{
  "id": "gke-staging", "name": "GKE staging", "kind": "kubernetes",
  "environment": "staging", "provider": "gke",
  "kube_context": "gke_my-project_us-central1_staging",
  "allowed_namespaces": ["shop"],
  "credential": {"service_account": "agent-experimenter",
                 "gcp_service_account": "chaosagent@my-project.iam.gserviceaccount.com"}
}
```

There are examples for every cloud: `examples/target-{eks,aks,gke}-staging.json`.

**4. Run against it.** The target's `kube_context` is used automatically. A
`--context` that names a different cluster is **refused** with exit 2. The
target's tier and namespace scope were registered for its own cluster and are
never applied to another.

```bash
chaosagent register examples/target-gke-staging.json
chaosagent run --target gke-staging --spec my-experiment.json \
    --prom-url https://<your Prometheus>
```

`chaosagent list` shows each target's provider and context.

A fault runs only in the cluster that admitted it. Chaos Mesh can forward a
fault to another cluster (`spec.remoteCluster`), which would skip that
cluster's checks. The Kyverno policy `require-local-cluster` refuses this for
every kind of fault, pods and VMs alike, whoever creates it.

### Per-provider notes

| | EKS | AKS | GKE |
|---|---|---|---|
| Chaos Mesh | supported | supported | Standard clusters only. Autopilot forbids the privileged daemon. |
| Prometheus | Amazon Managed Prometheus or your own | Azure Monitor managed Prometheus or your own | Google Managed Prometheus or your own |
| Workload identity field | `iam_role_arn` (IRSA / Pod Identity) | `azure_client_id` (Workload Identity) | `gcp_service_account` (Workload Identity) |
| Private control plane | Allow the control plane to reach the nodes on the admission webhooks' ports (Kyverno: TCP 9443). | same | Add a firewall rule from the control-plane range to the nodes for the webhook ports (Kyverno: TCP 9443). |

The workload-identity field must match the provider: an EKS target cannot
carry a GCP service account. The field records which cloud identity the agent
is bound to on that cloud. Faults and load run in the cluster, so today's runs
do not call a cloud API with it.

## VM groups (AWS, Azure, GCP, on-prem)

A **VM group** is a set of machines running chaosd. Each machine is registered
as a Chaos Mesh `PhysicalMachine` object in one namespace of a cluster that
runs Chaos Mesh, usually a cluster in the same network. That namespace is the
group's scope, just as a namespace is a Kubernetes target's scope. The same
`chaos-enabled=true` opt-in, Kyverno policies and policy engine apply.

### Set one up

**1. Opt in a namespace for the group** (in the cluster that will drive it):

```bash
scripts/install-cluster.sh --context <context> --provider eks --vm-namespace vms
```

This labels `vms` with `chaos-enabled=true`, applies the experimenter Role
there, and gives the experimenter the one cluster-wide grant VM faults need.
That grant is `use` on `physicalmachinechaos`, and it writes nothing. Without
it, Chaos Mesh's admission webhook refuses every `PhysicalMachineChaos` the
experimenter submits ("forbidden to use physicalmachinechaos on cluster").

**2. Register each VM.** This signs its chaosd certificate with the cluster's
chaosd CA and creates its `PhysicalMachine`:

```bash
scripts/add-vm.sh --context <context> --namespace vms --name checkout-1 \
    --address 10.0.3.14 --label app=checkout
# -> ./chaosd-certs/checkout-1/{ca.crt,chaosd.crt,chaosd.key}
```

Pass `--csr` with a CSR generated on the VM if its private key must never
leave it.

**3. Install chaosd on the VM** with those files, as root:

```bash
sudo scripts/install-chaosd.sh --certs /path/to/checkout-1
```

The script installs chaosd and the tools it drives (stress-ng, tc, ipset,
iptables) and runs chaosd under systemd. chaosd takes faults only on its mTLS
port (TCP 31768), from a client holding a certificate signed by the cluster's
chaosd CA. It also always opens a plain-HTTP port (TCP 31767), which answers
only health and version once certificates are set, as the script requires.
Nothing uses that port, so as a second layer the script drops it with an
iptables and ip6tables rule, for the machine's own users too, and re-applies
the rule before every start. It also turns chaosd's pprof server off. Feed the
script to the machine however you provision it:

| Cloud | How to run it at boot |
|---|---|
| AWS EC2 | user data, or SSM Run Command `AWS-RunShellScript` |
| Azure VM | custom data (cloud-init), or Run Command |
| GCP Compute Engine | `startup-script` metadata |
| on-prem | cloud-init, your configuration management, or by hand |

**Renewing a machine's certificate.** Run `add-vm.sh` and then
`install-chaosd.sh` again for each VM in either of these cases:

- **After upgrading the Chaos Mesh chart.** Every `helm upgrade` of it creates a
  new chaosd CA, and the controller can no longer reach machines that hold a
  certificate from the old one. A fault running at that moment is not undone on
  the machine, so never upgrade during an experiment.
- **Within a year.** The certificates `add-vm.sh` signs are valid for 365 days.

**4. Open one port.** Allow TCP 31768 to the VMs **from the cluster's nodes
only**, using a security group, NSG or firewall rule. That is the port the
Chaos Mesh controller dials. Never open 31767, chaosd's plain-HTTP port.

**5. Let Prometheus see the machines.** Scrape them (node_exporter, and the
service they run) with the label `namespace="vms"`. The incident-freeze probe
and your steady-state queries then work exactly as they do for pods:

```yaml
- job_name: vms
  static_configs:   # or ec2_sd_configs / azure_sd_configs / gce_sd_configs
    - targets: ["10.0.3.14:9100", "10.0.3.15:9100"]
      labels: {namespace: vms}
```

**6. Register the group and run.** These are the same commands as for a
cluster:

```bash
chaosagent register examples/target-aws-vms-staging.json
chaosagent run --target aws-vms-staging --spec examples/experiment-aws-vm-network-latency.json
```

### Faults on VMs

| `fault_type` | chaosd action | Parameter block |
|---|---|---|
| `cpu_stress` | `stress-cpu` | `stress.cpu_workers` and `stress.cpu_load_percent` |
| `memory_stress` | `stress-mem` | `stress.memory_size` (no `memory_workers`) |
| `network_latency` | `network-delay` | `network.device`, `network.destination`, `latency_ms` (optional `jitter_ms`, `correlation_percent`) |
| `network_loss` | `network-loss` | `network.device`, `network.destination`, `loss_percent` |
| `network_partition` | `network-partition` | `network.device`, `network.destination`, `direction` `to` or `from` |
| `process_kill` | `process` | `process.name` (process name or PID), `process.signal` 9 or 15 |

`fault.selector` matches `PhysicalMachine` labels. `fault.ratio` is the share
of the matched machines that get the fault. Any other fault type is refused
for a VM group, as are `container_names` and `load`.

**Network faults affect IPv4 traffic only.** chaosd picks out the destination
with iptables and an IPv4 ipset, and it resolves a hostname to its IPv4
addresses. On a dual-stack machine, traffic that reaches the same destination
over IPv6 is neither delayed, dropped nor partitioned. The experiment then
measures nothing. Make sure the traffic you are testing uses IPv4. That
includes your Prometheus scrapes, if a hypothesis depends on them.

After a network fault ends, chaosd leaves its emptied `CHAOS-*` iptables
chains and its ipsets on the machine. Nothing references them any more and
they match no traffic.

### What keeps a VM fault bounded

- **Tier.** A prod VM group is refused like a prod cluster (`env-scope`).
- **Opt-in, three times.** A machine can be hit only if all three hold. chaosd
  is installed on it with a certificate from this cluster's CA. It is
  registered as a `PhysicalMachine` by an operator (the agent has no write on
  `physicalmachines`). And it sits in a namespace labelled
  `chaos-enabled=true` (`require-chaos-namespace`, in the engine and in
  Kyverno).
- **No way around the registry.** The Kyverno policy
  `require-registered-machines` refuses a `PhysicalMachineChaos` that names raw
  chaosd addresses (`spec.address`) or individual machines
  (`spec.selector.physicalMachines`), or that selects machines in any namespace
  but its own.
- **No commands on the machine.** chaosd runs as root, and Chaos Mesh accepts
  43 machine actions, one of which (`user_defined`) runs any command. The same
  policy allows only the six in the table above. It also refuses
  `process.recoverCmd` and raw stress-ng flags (`options`). It applies to
  everyone, so a hand-written `PhysicalMachineChaos` in the cluster is held to
  the same list, as is one created by a `Schedule` or `Workflow`.
- **Blast radius.** At most 50% of the matched machines (`fault-blast-radius`
  and `cap-blast-radius`), rounded down. A group of one machine therefore gets
  no fault, and the run ends "never took effect" rather than claiming a
  result. Register at least two machines.
- **Self-revert.** Every fault carries a duration of at most 900 s. The Chaos
  Mesh controller undoes it when that ends, or the moment chaosagent deletes
  the CR (rollback, auto-abort, Ctrl-C, `SIGTERM`).
- **Network faults name their destination.** A loss or partition on all of a
  machine's traffic would also cut off the controller that has to undo it, so
  a VM network fault must name one IPv4 address, CIDR block or hostname. A
  block wider than /8 is refused. Nothing checks a narrower block against your
  network, so choose one that leaves out the cluster's nodes.
- **A killed process is not restarted by chaosagent.** Only the machine's own
  supervisor (systemd `Restart=`, a container runtime) brings it back. Whether
  it does is what a `process_kill` experiment measures.

### The in-cluster agent with a VM group

The Helm chart can serve a VM group alongside the cluster:

```bash
helm install chaosagent deploy/helm/chaosagent -n chaos-agent-system --create-namespace \
    --set target.environment=staging --set 'namespaces={shop}' \
    --set 'machines.namespaces={vms}' --set machines.provider=aws \
    --take-ownership --force-conflicts    # Helm 3.17+: --take-ownership only
```

The chart needs the k6 operator, so run `install-cluster.sh` with `--with-k6`.
The last line is for a cluster that script has prepared: it already applied the
policies and RBAC the chart contains, and Helm refuses to install over objects
it does not own. The release owns them from then on, so `helm uninstall` removes
them, admission policies included. Run the script again if you keep using the
cluster from the command line.

Specs for the VM group use `"target_id": "vms"` (`machines.targetId`).
`chaosagent agent plan --namespace vms` plans a VM experiment. A namespace holds
workloads or machines, never both. The chart refuses an overlap.

## Try it locally

A kind cluster plus Ubuntu containers standing in for VMs. Each container goes
through the same `add-vm.sh` and `install-chaosd.sh` steps as a real VM. The
kind network is dual-stack, so the rig's Prometheus scrapes the machines by
IPv4 address (see the IPv4 note above):

```bash
kind create cluster --name chaosagent
scripts/install-cluster.sh --context kind-chaosagent --provider kind --vm-namespace vms
scripts/vm-rig-up.sh            # two machines + a Prometheus on localhost:9091
chaosagent register examples/target-local-vms.json
chaosagent run --target local-vms --spec examples/experiment-vm-cpu.json \
    --prom-url http://localhost:9091
scripts/vm-rig-down.sh
```
