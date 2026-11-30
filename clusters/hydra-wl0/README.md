# hydra-wl0

The first cluster Hydra built from nothing (PET-16 / PET-17): three kube-vip
fronted control-plane nodes and two workers, all VMs created through
`cluster-api-provider-hydra`.

## Why this cluster has its own path

hydra-wl0's Applications live in this tree only. The hand-built home cluster's top-level
`apps/` tree, which was wrong for this cluster (its Cilium used pod CIDR `10.0.0.0/8` and kube-proxy
replacement, and its MetalLB pool `192.168.15.200-250` sat inside the site's DHCP range), was
retired in PET-95. MetalLB is deliberately not part of this cluster.

Sharing what is genuinely shareable is still the goal — `apps/storage.yaml` here
points straight at the top-level `infrastructure/storage`, because that manifest
has nothing cluster-specific in it. Restructuring so the split is by *what varies*
rather than by copy-paste is PET-18.

## Cilium is hydra's, not Argo CD's

Since PET-101, hydra-wl0's Cilium is installed and kept in step by Cluster API Add-on Provider Helm
on the management cluster. The input is `cni: hydra` and `ciliumVersion` in [`hydra.yaml`](hydra.yaml),
applied with the `hydra` CLI. Argo CD used to own it through `clusters/hydra-wl0/apps/cilium.yaml`; that Application had
no finalizer, so deleting it left Cilium running for CAAPH to keep.

- **Change Cilium** (version, MTU) in `hydra.yaml`, then `hydra cluster plan` and `hydra cluster apply`.
- **Never add an Argo CD Application for it** here, and never remove the Cluster's
  `cni.hydra.io/cilium` label: that uninstalls Cilium from the running cluster.
- **`kube-system/cilium-ca` is not rendered by the chart** (Hubble certificates come from certgen). It
  carries `helm.sh/resource-policy: keep`; do not delete it, or certgen mints a new CA.

## Bootstrapping

```
kubectl apply -n argocd -f https://raw.githubusercontent.com/argoproj/argo-cd/stable/manifests/install.yaml --server-side
kubectl apply -f clusters/hydra-wl0/root-app.yaml
```

These commands assume the current context is hydra-wl0 and Argo CD's namespace
already exists; see the [root bootstrap instructions](../../README.md#bootstrap-and-manual-prerequisites)
for commands with explicit contexts and the Cilium prerequisite.

Argo CD then reconciles the Applications in this tree. Cluster Autoscaler still
requires [manual management RBAC, credential setup, and node-group annotations](cluster-autoscaler/README.md#setup).
