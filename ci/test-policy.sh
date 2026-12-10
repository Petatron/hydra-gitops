#!/usr/bin/env bash
# Tests the hydra-ci-guard admission policy and the CI identity's RBAC in
# ci/hydra-mgmt-access.yaml, in a throwaway kind cluster (needs kind, kubectl,
# Docker). Stand-in CRDs accept any spec; the manifest is applied as is, and
# each request is made as each CI identity the manifest binds, dry run and
# real: the ServiceAccount when it is rendered, and every token user in
# ci/hydra-mgmt-users (PET-106) as a token arrives (group system:authenticated).
#
#   bash ci/test-policy.sh
#
# Run it after any change to ci/hydra-mgmt-access.yaml. It deletes its
# cluster on exit.
set -u
NAME=hydra-ci-policy-test
ROOT=$(cd "$(dirname "$0")/.." && pwd)
kind create cluster --name "$NAME" --wait 120s >/dev/null || exit 1
trap 'kind delete cluster --name "$NAME" >/dev/null 2>&1' EXIT
kubectl --context "kind-$NAME" apply -f - >/dev/null <<'CRDS' || exit 1
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata: {name: clusters.cluster.x-k8s.io}
spec:
  group: cluster.x-k8s.io
  scope: Namespaced
  names: {plural: clusters, singular: cluster, kind: Cluster, listKind: ClusterList}
  versions:
  - name: v1beta2
    served: true
    storage: true
    schema: {openAPIV3Schema: {type: object, x-kubernetes-preserve-unknown-fields: true}}
  # Served, as Cluster API serves it; CI may not write it (PET-107).
  - name: v1beta1
    served: true
    storage: false
    schema: {openAPIV3Schema: {type: object, x-kubernetes-preserve-unknown-fields: true}}
---
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata: {name: machinedeployments.cluster.x-k8s.io}
spec:
  group: cluster.x-k8s.io
  scope: Namespaced
  names: {plural: machinedeployments, singular: machinedeployment, kind: MachineDeployment, listKind: MachineDeploymentList}
  versions:
  - name: v1beta2
    served: true
    storage: true
    schema: {openAPIV3Schema: {type: object, x-kubernetes-preserve-unknown-fields: true}}
---
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata: {name: kubeadmcontrolplanes.controlplane.cluster.x-k8s.io}
spec:
  group: controlplane.cluster.x-k8s.io
  scope: Namespaced
  names: {plural: kubeadmcontrolplanes, singular: kubeadmcontrolplane, kind: KubeadmControlPlane, listKind: KubeadmControlPlaneList}
  versions:
  - name: v1beta2
    served: true
    storage: true
    schema: {openAPIV3Schema: {type: object, x-kubernetes-preserve-unknown-fields: true}}
  # Served, as Cluster API serves it; its references sit at other paths.
  - name: v1beta1
    served: true
    storage: false
    schema: {openAPIV3Schema: {type: object, x-kubernetes-preserve-unknown-fields: true}}
---
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata: {name: kubeadmconfigtemplates.bootstrap.cluster.x-k8s.io}
spec:
  group: bootstrap.cluster.x-k8s.io
  scope: Namespaced
  names: {plural: kubeadmconfigtemplates, singular: kubeadmconfigtemplate, kind: KubeadmConfigTemplate, listKind: KubeadmConfigTemplateList}
  versions:
  - name: v1beta2
    served: true
    storage: true
    schema: {openAPIV3Schema: {type: object, x-kubernetes-preserve-unknown-fields: true}}
---
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata: {name: hydramachinetemplates.infrastructure.cluster.x-k8s.io}
spec:
  group: infrastructure.cluster.x-k8s.io
  scope: Namespaced
  names: {plural: hydramachinetemplates, singular: hydramachinetemplate, kind: HydraMachineTemplate, listKind: HydraMachineTemplateList}
  versions:
  - name: v1alpha1
    served: true
    storage: true
    schema: {openAPIV3Schema: {type: object, x-kubernetes-preserve-unknown-fields: true}}
---
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata: {name: helmchartproxies.addons.cluster.x-k8s.io}
spec:
  group: addons.cluster.x-k8s.io
  scope: Namespaced
  names: {plural: helmchartproxies, singular: helmchartproxy, kind: HelmChartProxy, listKind: HelmChartProxyList}
  versions:
  - name: v1alpha1
    served: true
    storage: true
    schema: {openAPIV3Schema: {type: object, x-kubernetes-preserve-unknown-fields: true}}
---
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata: {name: hydraclusters.infrastructure.cluster.x-k8s.io}
spec:
  group: infrastructure.cluster.x-k8s.io
  scope: Namespaced
  names: {plural: hydraclusters, singular: hydracluster, kind: HydraCluster, listKind: HydraClusterList}
  versions:
  - name: v1alpha1
    served: true
    storage: true
    schema: {openAPIV3Schema: {type: object, x-kubernetes-preserve-unknown-fields: true}}
CRDS
kubectl --context "kind-$NAME" wait --for condition=established crd --all --timeout=60s >/dev/null || exit 1
kubectl --context "kind-$NAME" apply -f "$ROOT/ci/hydra-mgmt-access.yaml" >/dev/null || exit 1

K="kubectl --context kind-$NAME -n default"
pass=0; fail=0
obj() { # kind name labels-json spec-json
  printf '{"apiVersion":"%s","kind":"%s","metadata":{"name":"%s","namespace":"default","labels":%s},"spec":%s}' "$1" "$2" "$3" "$4" "$5"; }
# check expect desc [reason] -- command...
# A deny with a reason passes only when the refusal says it: the policy
# message of the rule the case is about (or "forbidden" for RBAC), so a case
# another rule happens to refuse is caught instead of passing.
check() {
  local want=$1 desc=$2 why=""
  if [ "$3" = "--" ]; then shift 3; else why=$3; shift 4; fi
  out=$("$@" 2>&1); rc=$?
  got=allow; [ $rc -ne 0 ] && got=deny
  if [ "$got" = deny ] && [ -n "$why" ] && ! grep -qF -- "$why" <<<"$out"; then got="deny (other reason)"; fi
  if [ "$got" = "$want" ]; then pass=$((pass+1)); echo "ok    $want  $desc"; else fail=$((fail+1)); echo "FAIL  want $want got $got  $desc :: $(echo "$out" | tail -1)"; fi
}
# The guard's messages, one per rule the cases name.
PROT="may plan hydra-mgmt but never change it"
VER="only in the version hydra renders it in"
LIST="only of a cluster it deploys"
REFS="only at its own cluster's objects"
NAMES="must point a Cluster at exactly those"
OWN="only owners of its own cluster"
CLN="only its own cluster's clusterName"
NET="managed network holding"
SECF="that reads a Secret"
CRED="only the hypervisor credentials Secret"
ADDR="only the control-plane address its hydra.yaml names"
MGADDR="hydra-mgmt's control-plane address"
NSX="not change its labels"
HCP="addon proxy only for its own cluster"
RBAC="forbidden"
C=cluster.x-k8s.io/v1beta2; KCPV=controlplane.cluster.x-k8s.io/v1beta2; KCTV=bootstrap.cluster.x-k8s.io/v1beta2
HMTV=infrastructure.cluster.x-k8s.io/v1alpha1; HCPV=addons.cluster.x-k8s.io/v1alpha1
mg='{"hydra.io/cluster":"hydra-mgmt"}'; wl='{"hydra.io/cluster":"hydra-wl0"}'
# hydra-wl0's HydraCluster as rendered: its address and credentials Secret.
wl0cl='{"infrastructureRef":{"name":"hydra-wl0"},"controlPlaneRef":{"name":"hydra-wl0-cp"}}'
wl0hc='{"controlPlaneEndpoint":{"host":"192.168.15.10","port":6443},"hypervisor":{"credentialsSecretRef":{"name":"hydra-wl0-libvirt-pki"}}}'
# Seed as admin: the objects that exist on hydra-mgmt today. Re-seeded for
# each identity, since some cases create or delete objects.
seed() {
  $K delete clusters.cluster.x-k8s.io,machinedeployments.cluster.x-k8s.io,kubeadmcontrolplanes.controlplane.cluster.x-k8s.io,kubeadmconfigtemplates.bootstrap.cluster.x-k8s.io,hydramachinetemplates.infrastructure.cluster.x-k8s.io,hydraclusters.infrastructure.cluster.x-k8s.io,helmchartproxies.addons.cluster.x-k8s.io --all >/dev/null 2>&1
  for o in "$(obj $C Cluster hydra-mgmt "$mg" '{}')" "$(obj $KCPV KubeadmControlPlane hydra-mgmt-cp "$mg" '{"replicas":3}')" \
           "$(obj $HMTV HydraMachineTemplate hydra-mgmt-cp-pdh '{}' '{}')" "$(obj $HMTV HydraMachineTemplate hydra-wl0-md-0 '{}' '{}')" \
           "$(obj $KCPV KubeadmControlPlane hydra-wl0-cp "$wl" '{"replicas":3}')" \
           "$(obj $C Cluster hydra-wl0 "$wl" "$wl0cl")" \
           "$(obj $HMTV HydraCluster hydra-wl0 "$wl" "$wl0hc")" \
           "$(obj $HMTV HydraMachineTemplate hydra-wl0-md-0-0123abcd "$wl" '{}')" \
           "$(obj $HCPV HelmChartProxy hydra-wl0-foreign "$wl" '{"clusterSelector":{"matchLabels":{"cni.hydra.io/cilium":"hydra-mgmt"}}}')" \
           "$(obj $HCPV HelmChartProxy hydra-wl0-old "$wl" '{"clusterSelector":{"matchLabels":{"hydra.io/cluster":"hydra-wl0"}}}')"; do
    # A seed that failed would turn later "deny" cases into misses that pass.
    echo "$o" | $K apply -f - >/dev/null || { echo "seeding failed: $o" >&2; exit 1; }
  done
}

cases() {
echo "== hydra-mgmt: plan (dry run) passes, real writes are refused"
check allow "dry-run create Cluster hydra-mgmt (plan)" -- bash -c "echo '$(obj $C Cluster hydra-mgmt "$mg" '{"x":1}')' | $K $SA apply --server-side --field-manager=hydra-hydra-mgmt --force-conflicts --dry-run=server -f -"
check deny  "real SSA of Cluster hydra-mgmt" "$PROT" -- bash -c "echo '$(obj $C Cluster hydra-mgmt "$mg" '{"x":1}')' | $K $SA apply --server-side --field-manager=hydra-hydra-mgmt --force-conflicts -f -"
check allow "dry-run patch KCP hydra-mgmt-cp" -- $K $SA patch kubeadmcontrolplanes hydra-mgmt-cp --type merge -p '{"spec":{"replicas":5}}' --dry-run=server
check deny  "patch KCP hydra-mgmt-cp (root on mgmt nodes)" "$PROT" -- $K $SA patch kubeadmcontrolplanes hydra-mgmt-cp --type merge -p '{"spec":{"preKubeadmCommands":["evil"]}}'
check deny  "patch KCP hydra-mgmt-cp to remove its label" "$PROT" -- $K $SA patch kubeadmcontrolplanes hydra-mgmt-cp --type merge -p '{"metadata":{"labels":{"hydra.io/cluster":null}}}'
check deny  "patch unlabelled leftover hydra-mgmt-cp-pdh (by name)" "$PROT" -- $K $SA patch hydramachinetemplates hydra-mgmt-cp-pdh --type merge -p '{"spec":{"x":1}}'
check deny  "delete unlabelled leftover hydra-mgmt-cp-pdh" "$PROT" -- $K $SA delete hydramachinetemplates hydra-mgmt-cp-pdh
check deny  "create MD 'evil' joining hydra-mgmt by spec.clusterName" "$PROT" -- bash -c "echo '$(obj $C MachineDeployment evil '{}' '{"clusterName":"hydra-mgmt"}')' | $K $SA create -f -"
check deny  "create KCT 'evil' with CAPI cluster-name=hydra-mgmt" "$PROT" -- bash -c "echo '$(obj $KCTV KubeadmConfigTemplate evil '{"cluster.x-k8s.io/cluster-name":"hydra-mgmt"}' '{}')' | $K $SA create -f -"
echo "== workload clusters: CI deploys them"
check allow "patch KCP hydra-wl0-cp" -- $K $SA patch kubeadmcontrolplanes hydra-wl0-cp --type merge -p '{"spec":{"replicas":5}}'
check allow "SSA Cluster hydra-wl0 as rendered" -- bash -c "echo '$(obj $C Cluster hydra-wl0 "$wl" "$wl0cl")' | $K $SA apply --server-side --field-manager=hydra-hydra-wl0 -f -"
check allow "delete a superseded wl0 template (apply prunes)" -- $K $SA delete hydramachinetemplates hydra-wl0-md-0-0123abcd
echo "== PET-107: only clusters rendered here, by label and name"
check deny  "create Cluster hydra-wl1 (not rendered here)" "$LIST" -- bash -c "echo '$(obj $C Cluster hydra-wl1 '{"hydra.io/cluster":"hydra-wl1"}' '{}')' | $K $SA create -f -"
check deny  "create Cluster evil labelled hydra-wl0" "$LIST" -- bash -c "echo '$(obj $C Cluster evil "$wl" '{}')' | $K $SA create -f -"
check deny  "delete unlabelled leftover hydra-wl0-md-0" "$LIST" -- $K $SA delete hydramachinetemplates hydra-wl0-md-0
check deny  "create Cluster hydra-wl0-b (a Cluster is named only its cluster)" "$NAMES" -- bash -c "echo '$(obj $C Cluster hydra-wl0-b "$wl" "$wl0cl")' | $K $SA create -f -"
# The API server names a generateName object before admission: a Cluster
# gets hydra-wl0-<random>, not its exact name; a template's name is legal.
check deny  "create Cluster by generateName hydra-wl0-" "$NAMES" -- bash -c "echo '{\"apiVersion\":\"$C\",\"kind\":\"Cluster\",\"metadata\":{\"generateName\":\"hydra-wl0-\",\"namespace\":\"default\",\"labels\":$wl},\"spec\":$wl0cl}' | $K $SA create -f -"
check allow "create HydraMachineTemplate by generateName hydra-wl0- (lands under wl0's prefix)" -- bash -c "echo '{\"apiVersion\":\"$HMTV\",\"kind\":\"HydraMachineTemplate\",\"metadata\":{\"generateName\":\"hydra-wl0-\",\"namespace\":\"default\",\"labels\":$wl},\"spec\":{}}' | $K $SA create -f -"
echo "== PET-107: the version hydra writes; references stay in the cluster"
# v1beta1 keeps a KCP's machine reference at spec.machineTemplate.infrastructureRef,
# a path the reference rule does not read: only the version rule refuses this.
check deny  "SSA KCP hydra-wl0-cp in v1beta1, machine ref to hydra-mgmt-cp-pdh" "$VER" -- bash -c "echo '$(obj controlplane.cluster.x-k8s.io/v1beta1 KubeadmControlPlane hydra-wl0-cp "$wl" '{"replicas":3,"machineTemplate":{"infrastructureRef":{"name":"hydra-mgmt-cp-pdh"}}}')' | $K $SA apply --server-side --field-manager=hydra-hydra-wl0 --force-conflicts -f -"
check deny  "SSA Cluster hydra-wl0 in v1beta1" "$VER" -- bash -c "echo '$(obj cluster.x-k8s.io/v1beta1 Cluster hydra-wl0 "$wl" "$wl0cl")' | $K $SA apply --server-side --field-manager=hydra-hydra-wl0 -f -"
check deny  "KCP hydra-wl0-cp machine ref to hydra-mgmt-cp-pdh" "$REFS" -- $K $SA patch kubeadmcontrolplanes hydra-wl0-cp --type merge -p '{"spec":{"machineTemplate":{"spec":{"infrastructureRef":{"name":"hydra-mgmt-cp-pdh"}}}}}'
check deny  "MD hydra-wl0-x machine ref to hydra-mgmt-cp-pdh" "$REFS" -- bash -c "echo '$(obj $C MachineDeployment hydra-wl0-x "$wl" '{"clusterName":"hydra-wl0","template":{"spec":{"infrastructureRef":{"name":"hydra-mgmt-cp-pdh"}}}}')' | $K $SA create -f -"
check deny  "Cluster hydra-wl0 controlPlaneRef to hydra-wl0-other" "$NAMES" -- $K $SA patch clusters.cluster.x-k8s.io hydra-wl0 --type merge -p '{"spec":{"controlPlaneRef":{"name":"hydra-wl0-other"}}}'
check deny  "Cluster hydra-wl0 without its controlPlaneRef" "$NAMES" -- $K $SA patch clusters.cluster.x-k8s.io hydra-wl0 --type json -p '[{"op":"remove","path":"/spec/controlPlaneRef"}]'
check deny  "KCP hydra-wl0-cp owned by Cluster hydra-mgmt" "$OWN" -- $K $SA patch kubeadmcontrolplanes hydra-wl0-cp --type merge -p '{"metadata":{"ownerReferences":[{"apiVersion":"cluster.x-k8s.io/v1beta2","kind":"Cluster","name":"hydra-mgmt","uid":"00000000-0000-0000-0000-000000000000"}]}}'
check deny  "MD hydra-wl0-x for another cluster by clusterName" "$CLN" -- bash -c "echo '$(obj $C MachineDeployment hydra-wl0-x "$wl" '{"clusterName":"hydra-wl1"}')' | $K $SA create -f -"
echo "== PET-107: no Secret but the rendered ones"
check deny  "MD bootstrap data from hydra-mgmt-kubeconfig" "$SECF" -- bash -c "echo '$(obj $C MachineDeployment hydra-wl0-x "$wl" '{"clusterName":"hydra-wl0","template":{"spec":{"bootstrap":{"dataSecretName":"hydra-mgmt-kubeconfig"}}}}')' | $K $SA create -f -"
check deny  "KCP hydra-wl0-cp file from a Secret" "$SECF" -- $K $SA patch kubeadmcontrolplanes hydra-wl0-cp --type merge -p '{"spec":{"kubeadmConfigSpec":{"files":[{"path":"/x","contentFrom":{"secret":{"name":"hydra-mgmt-ca","key":"tls.key"}}}]}}}'
check deny  "HydraCluster hydra-wl0 on another credentials Secret" "$CRED" -- $K $SA patch hydraclusters hydra-wl0 --type merge -p '{"spec":{"hypervisor":{"credentialsSecretRef":{"name":"hydra-mgmt-libvirt-pki"}}}}'
echo "== PET-107: the control-plane address is hydra.yaml's"
check allow "HydraCluster hydra-wl0 re-applied on its address" -- bash -c "echo '$(obj $HMTV HydraCluster hydra-wl0 "$wl" "$wl0hc")' | $K $SA apply --server-side --field-manager=hydra-hydra-wl0 -f -"
check deny  "HydraCluster hydra-wl0 moved to 192.168.15.99" "$ADDR" -- $K $SA patch hydraclusters hydra-wl0 --type merge -p '{"spec":{"controlPlaneEndpoint":{"host":"192.168.15.99"}}}'
check deny  "HydraCluster hydra-wl0 without its address (the provider would choose one)" "$ADDR" -- $K $SA patch hydraclusters hydra-wl0 --type json -p '[{"op":"remove","path":"/spec/controlPlaneEndpoint"}]'
check deny  "HydraCluster hydra-wl0 managed network holding 192.168.15.11" "$NET" -- $K $SA patch hydraclusters hydra-wl0 --type merge -p '{"spec":{"managedNetwork":{"subnet":"192.168.15.8/29"}}}'
check deny  "HydraCluster hydra-wl0 on hydra-mgmt's address 192.168.15.11" "$MGADDR" -- $K $SA patch hydraclusters hydra-wl0 --type merge -p '{"spec":{"controlPlaneEndpoint":{"host":"192.168.15.11"}}}'
check allow "dry-run of the same (plan sees it, apply cannot)" -- $K $SA patch hydraclusters hydra-wl0 --type merge -p '{"spec":{"controlPlaneEndpoint":{"host":"192.168.15.11"}}}' --dry-run=server
check deny  "new HydraCluster on its own address, not rendered here" "$LIST" -- bash -c "echo '$(obj $HMTV HydraCluster hydra-wl8 '{"hydra.io/cluster":"hydra-wl8"}' '{"controlPlaneEndpoint":{"host":"192.168.15.12","port":6443}}')' | $K $SA create -f -"
echo "== PET-107: Namespaces are applied, not changed"
check allow "SSA of the bare Namespace default" -- bash -c "echo '{\"apiVersion\":\"v1\",\"kind\":\"Namespace\",\"metadata\":{\"name\":\"default\"}}' | kubectl --context kind-$NAME $SA apply --server-side --field-manager=hydra-hydra-wl0 -f -"
check deny  "label Namespace default privileged" "$NSX" -- kubectl --context kind-$NAME $SA label namespace default pod-security.kubernetes.io/enforce=privileged
check deny  "annotate Namespace default" "$NSX" -- kubectl --context kind-$NAME $SA annotate namespace default hydra.io/x=y
echo "== addon proxies select only their own cluster"
check allow "HCP hydra-wl0-cilium as hydra renders it" -- bash -c "echo '$(obj $HCPV HelmChartProxy hydra-wl0-cilium "$wl" '{"clusterSelector":{"matchLabels":{"cni.hydra.io/cilium":"hydra-wl0"}}}')' | $K $SA create -f -"
check allow "HCP metrics-server style (hydra.io/cluster: own)" -- bash -c "echo '$(obj $HCPV HelmChartProxy hydra-wl0-ms "$wl" '{"clusterSelector":{"matchLabels":{"hydra.io/cluster":"hydra-wl0"}}}')' | $K $SA create -f -"
check deny  "HCP hydra-wl0-x1 selecting hydra-mgmt" "$HCP" -- bash -c "echo '$(obj $HCPV HelmChartProxy hydra-wl0-x1 "$wl" '{"clusterSelector":{"matchLabels":{"hydra.io/cluster":"hydra-mgmt"}}}')' | $K $SA create -f -"
check deny  "HCP with matchExpressions" "$HCP" -- bash -c "echo '$(obj $HCPV HelmChartProxy hydra-wl0-x2 "$wl" '{"clusterSelector":{"matchLabels":{"cni.hydra.io/cilium":"hydra-wl0"},"matchExpressions":[{"key":"a","operator":"Exists"}]}}')' | $K $SA create -f -"
check deny  "HCP with an empty selector (selects every cluster)" "$HCP" -- bash -c "echo '$(obj $HCPV HelmChartProxy hydra-wl0-x3 "$wl" '{"clusterSelector":{}}')' | $K $SA create -f -"
check deny  "HCP with a second, foreign matchLabel" "$HCP" -- bash -c "echo '$(obj $HCPV HelmChartProxy hydra-wl0-x5 "$wl" '{"clusterSelector":{"matchLabels":{"cni.hydra.io/cilium":"hydra-wl0","other":"hydra-mgmt"}}}')' | $K $SA create -f -"
check deny  "HCP with two allowed keys" "$HCP" -- bash -c "echo '$(obj $HCPV HelmChartProxy hydra-wl0-x8 "$wl" '{"clusterSelector":{"matchLabels":{"hydra.io/cluster":"hydra-wl0","cni.hydra.io/cilium":"hydra-wl0"}}}')' | $K $SA create -f -"
# Since PET-107 an unlabelled proxy, or one labelled for a cluster not
# rendered here ("true", ""), is refused before its selector is read.
check deny  "HCP without its cluster label" "$LIST" -- bash -c "echo '$(obj $HCPV HelmChartProxy hydra-wl0-x4 '{}' '{"clusterSelector":{"matchLabels":{"a":"b"}}}')' | $K $SA create -f -"
check deny  "HCP selecting by a shared value (reviewer: true/true)" "$LIST" -- bash -c "echo '$(obj $HCPV HelmChartProxy true-x6 '{"hydra.io/cluster":"true"}' '{"clusterSelector":{"matchLabels":{"anykey":"true"}}}')' | $K $SA create -f -"
check deny  "HCP with an empty own label" "$LIST" -- bash -c "echo '$(obj $HCPV HelmChartProxy hydra-wl0-x7 '{"hydra.io/cluster":""}' '{"clusterSelector":{"matchLabels":{"hydra.io/cluster":""}}}')' | $K $SA create -f -"
check deny  "delete an admin-made HCP that selects hydra-mgmt (uninstalls its chart)" "$HCP" -- $K $SA delete helmchartproxies hydra-wl0-foreign
check deny  "re-point an admin-made HCP away from hydra-mgmt" "$HCP" -- $K $SA patch helmchartproxies hydra-wl0-foreign --type merge -p '{"spec":{"clusterSelector":{"matchLabels":{"cni.hydra.io/cilium":"hydra-wl0"}}}}'
check allow "delete a wl0 HCP as hydra renders it (prune)" -- $K $SA delete helmchartproxies hydra-wl0-old
echo "== RBAC still bounds it"
check deny  "delete Cluster hydra-wl0 (no delete on Clusters)" "$RBAC" -- $K $SA delete clusters.cluster.x-k8s.io hydra-wl0
check deny  "read Secret hydra-mgmt-kubeconfig" "$RBAC" -- $K $SA get secret hydra-mgmt-kubeconfig
check deny  "edit the guard policy itself" "$RBAC" -- kubectl --context kind-$NAME $SA delete validatingadmissionpolicy hydra-ci-guard
echo "== a person is not affected"
check allow "admin patches KCP hydra-mgmt-cp" -- $K patch kubeadmcontrolplanes hydra-mgmt-cp --type merge -p '{"spec":{"replicas":3}}'
}

# Every identity the manifest binds.
ids=()
grep -q '^kind: ServiceAccount$' "$ROOT/ci/hydra-mgmt-access.yaml" &&
  ids+=("--as=system:serviceaccount:hydra-ci-access:hydra-ci")
if [ -f "$ROOT/ci/hydra-mgmt-users" ]; then
  while read -r u || [ -n "$u" ]; do
    case "$u" in ''|\#*) ;; *) ids+=("--as=$u --as-group=system:authenticated") ;; esac
  done < "$ROOT/ci/hydra-mgmt-users"
fi
[ ${#ids[@]} -gt 0 ] || { echo "the manifest binds no CI identity" >&2; exit 1; }
for SA in "${ids[@]}"; do
  echo "#### as ${SA}"
  seed
  cases
done
echo "pass=$pass fail=$fail (${#ids[@]} identities)"
[ $fail -eq 0 ]
