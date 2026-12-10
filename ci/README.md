# hydra deploy from GitHub Actions

`.github/workflows/hydra-deploy.yaml` (PET-102) plans `clusters/*/hydra.yaml` changes on pull
requests and applies them after merge, from a GitHub-hosted runner. The runner reaches the
management cluster's API through a Tailscale subnet route, and is allowed to reach nothing else in
the lab. The decisions are in `scripts/ci/hydra_deploy.py`; its tests run in the validate workflow.

## What happens

- **Pull request into `main`** (same repository; PRs from forks are never planned). The workflow,
  running `main`'s files, plans every `hydra.yaml` the PR changes, as it stands at the PR's head.
  It posts one comment with the plans and sets the commit status `hydra/plan`. Only then, and only
  if the status is `success`, does it record the plans, as the artifact `hydra-plan-<head sha>`.
  Each push to the PR plans again.
  - `success`: merging applies the plans, except for a plan-only cluster.
  - `failure`: a person has to look first, and nothing is recorded, so merging applies nothing (not
    even the PR's other clusters). One of these happened:
    - a plan has a `!` line: a refusal, or a note such as the one-time unprotected control-plane
      roll;
    - a `hydra.yaml` names a cluster other than its directory, or a namespace other than `default`;
    - the plans do not fit in one comment. A plan the reviewer could not read in full is not
      recorded, so merging applies nothing; the run's log has the full text;
    - the PR also changes the deploy machinery (anything under `.github/`, `scripts/ci/` or
      `ci/`). The plans are shown but not recorded, so merging applies nothing. See *Changing the
      machinery* below.
  - `error`: planning failed.
- **Merge.** Every run evaluates **every** cluster as `main`'s tip has it, so a run that GitHub
  dropped while it waited, or a merge that started no run, loses nothing. A cluster whose plan shows
  no changes is left alone. For a cluster with changes, the run takes the plan recorded on the PR
  whose merge last changed its `hydra.yaml`, and applies only if all of these hold:
  - the plan artifact came from this workflow on a pull request, before the merge;
  - the deploy machinery (`.github/`, `scripts/ci/`, `ci/`) on `main` is the same as when the plan
    was made. A PR planned before a machinery change merged has to be planned again (push to it,
    or close and reopen it);
  - `hydra.yaml` on `main` is byte for byte the one planned at the PR's final head;
  - planning `main` again gives exactly the same plan, with no `!` line;
  - that plan was never applied before. Each apply first marks the PR's head commit with the
    status `hydra/apply/<cluster>`, set by the workflow's own token, and a marked plan is never
    applied again automatically. A change rolled back by hand is therefore not re-applied when the
    live cluster is back where the plan started.

  Anything else blocks that cluster, and the run fails with the reason. A different plan means the
  live cluster drifted, or something changed it after the review. A blocked cluster is reported
  again on every run until it is resolved: on the merged PR's own run as a comment, otherwise in the
  run's log. A cluster that drifted
  with no PR behind the change blocks too, which makes every run a drift check.
- **Results** go in a comment on the merged PR, and in the run.
- **Merging is the approval.** A comment is for reading only; nothing written in one approves
  anything.

What it never does:
- pass `--prune-pools`, `--allow-remove`, `--adopt` or `--force-conflicts`;
- delete a cluster (removing a `hydra.yaml` deletes nothing);
- apply a direct push to `main`.

**hydra-mgmt is plan-only.** It is the cluster the workflow acts through, and its changes go after
an etcd backup, which CI cannot take. Its PRs get a plan. After merging, take the backup, then run
`hydra cluster apply` by hand. The admission policy below makes this a rule, not a convention.
On merge, and on every later run until it is applied, a hydra-mgmt with pending changes is reported
as `planonly` (a warning, not a failure), whatever PR made them: a merged `hydra.yaml` change, or a
hydra pin bump that renders it differently. A plan error or an invalid `hydra.yaml` still fails the
run.

## What the identity can do

Read this before giving the token to anything. `plan` is a server-side dry-run apply, and
Kubernetes authorizes a dry run like the real write. So the token holds write rights on the
Cluster API objects in `default`, and RBAC cannot narrow that.

- **Workload clusters (hydra-wl0): effectively admin.** Changing a control plane or bootstrap
  template runs commands on that cluster's nodes. Deploying those clusters is the token's job.
- **hydra-mgmt: plan only.** The ValidatingAdmissionPolicy `hydra-ci-guard` in
  `ci/hydra-mgmt-access.yaml` refuses every real (non-dry-run) create, update or delete by this
  identity of an object that is hydra-mgmt's. An object counts as hydra-mgmt's if any of these
  holds:
  - its `hydra.io/cluster` label is `hydra-mgmt`;
  - its `cluster.x-k8s.io/cluster-name` label is `hydra-mgmt`;
  - its `spec.clusterName` is `hydra-mgmt`;
  - its name is `hydra-mgmt` or starts with `hydra-mgmt-`. This covers older objects that carry no
    label.
- **Addon proxies select only their own cluster**, the way hydra renders them: exactly one
  `matchLabels` entry, keyed `cni.hydra.io/cilium` or `hydra.io/cluster`, whose value is the proxy's
  own non-empty `hydra.io/cluster` label. A proxy can't install a chart into hydra-mgmt.
- **A mistaken `controlPlaneEndpoint.host` equal to hydra-mgmt's address is refused.** This
  catches a mistake, not someone holding the token (see below).
- **Only the clusters rendered here, as hydra writes them** (hydra v0.14.0, PET-107). Every
  Cluster API object CI writes must carry a `hydra.io/cluster` label naming a cluster rendered
  here and be named `<cluster>` or `<cluster>-*`. It must be in the API version hydra writes. A
  Cluster and HydraCluster are named exactly `<cluster>`, the control plane `<cluster>-cp`, and
  the Cluster points at exactly those. References, owners, `spec.clusterName` and the
  `cluster-name` label stay inside the object's own cluster, on delete too.
- **No Secret but the rendered ones.** Fields hydra never renders that would have a controller
  read a Secret are refused (bootstrap `dataSecretName`, kubeadm `contentFrom` / `passwdFrom`,
  remediation templates, topology, addon credentials), and a HydraCluster may name only its own
  hypervisor credentials Secret.
- **Each cluster keeps the address its hydra.yaml gives.** A HydraCluster with a fixed address
  must carry it, and a managed network may not hold hydra-mgmt's address.
- **Namespaces are applied, not changed:** no label, annotation, finalizer, owner or spec change.
- **What it can never do:**
  - delete a Cluster, control plane, MachineDeployment or health check;
  - read any Secret but the named ones (never hydra-mgmt's own kubeconfig);
  - change RBAC or the policy.
- **The hypervisor client key.** It can read `hydra-wl0-libvirt-pki`, because apply checks the
  hypervisor credentials with a full read.

`bash ci/test-policy.sh` tests all of this in a throwaway kind cluster, in 56 cases. Run it after
any change to `ci/hydra-mgmt-access.yaml`, which happens whenever it is re-rendered. The cases:
- dry runs against hydra-mgmt pass;
- real writes to hydra-mgmt are refused, including unlabelled older objects and a new
  MachineDeployment that joins by `spec.clusterName`;
- writes to wl0 pass;
- foreign, shared-value, empty or multi-key proxy selectors are refused, and so is a cluster
  claiming hydra-mgmt's address;
- a proxy of another shape (one that selects hydra-mgmt, say) can't be deleted or re-pointed,
  which would uninstall its chart; a wl0 proxy as hydra renders it can be pruned;
- PET-107: unlisted, mislabelled and older-version writes, references, owners and `clusterName`
  into another cluster, Secret-reading fields, a moved or dropped address, and Namespace label or
  annotation changes are refused, while hydra's own re-apply and prune pass. Each refusal must
  carry the message of the rule the case is about, so a case another rule happens to refuse fails
  instead of passing. The API server names a `generateName` object before admission, so a Cluster
  made that way is refused (it is not named exactly `hydra-wl0`), while a template lands under
  `hydra-wl0-` like any other of wl0's;
- RBAC still blocks deletes and Secrets;
- a person is unaffected.

**What the policy cannot remove.** Root on wl0's nodes, which the token has by design, is root on
VMs that share hydra-mgmt's hypervisor, storage pool (`k8s-workers`) and bridge (`br0`). From
there, an attacker could:
- announce hydra-mgmt's address on the bridge;
- reach the hypervisor with the readable `hydra-wl0-libvirt-pki` client key;
- possibly clone another VM's disk, if the provider takes any volume as a base image (not
  checked).

Separating the management cluster's network and hypervisor credentials closes that; a policy
can't. Since hydra v0.14.0 the token can no longer change the `default` Namespace's labels;
apply only re-applies the bare Namespace.

## Setup (once)

1. **Network.** Done for PET-102:
   - the bastion advertises a `/32` route to the management API;
   - the Tailscale policy lets `tag:git-ci` reach only its port 6443;
   - the `lab-deploy` environment holds `TS_OIDC_CLIENT_ID` and `TS_OIDC_AUDIENCE`.

   `.github/workflows/lab-connectivity.yaml` re-checks this without credentials.
2. **The identity, its policy and its kubeconfig.** `ci/hydra-mgmt-access.yaml` is rendered by
   `hydra ci render` from every `clusters/*/hydra.yaml`, and validation fails when the committed
   copy differs from a fresh render (its error prints the exact command). A person applies it,
   since it is a new credential, with `hydra ci init` and the pinned hydra. Setup is not a CI step;
   run it from the merged `main`. Both commands take every cluster's file, built the same way, so
   `init` applies exactly what is committed. `init` renders from its `-f` flags and never reads
   the committed file:

   ```bash
   F=(); for f in clusters/*/hydra.yaml; do F+=(-f "$f"); done   # bash or zsh
   U=(); while read -r u || [ -n "$u" ]; do case "$u" in ''|\#*) ;; *) U+=(--user "$u") ;; esac; done < ci/hydra-mgmt-users
   hydra ci render --management clusters/hydra-mgmt/hydra.yaml "${F[@]}" "${U[@]}" --no-service-account -o ci/hydra-mgmt-access.yaml
   hydra ci init --management clusters/hydra-mgmt/hydra.yaml "${F[@]}" "${U[@]}" --no-service-account \
     --kubeconfig-out ci/hydra-mgmt.kubeconfig \
     --management-kubeconfig <management admin kubeconfig> [--bastion <user@host>] \
     --repo Petatron/hydra-gitops --env lab-deploy
   ```

   **No stored credential (PET-106).** CI authenticates as the token user in
   `ci/hydra-mgmt-users`, `github:repo:Petatron/hydra-gitops:environment:lab-deploy`.
   - hydra-mgmt's API server trusts that user's tokens: `spec.controlPlane.authentication` in
     `clusters/hydra-mgmt/hydra.yaml`, pinned to this repository, `hydra-deploy.yaml` on `main` and
     the `lab-deploy` environment. Those values were read from real runs of both jobs.
   - The workflow uses the committed `ci/hydra-mgmt.kubeconfig`. It holds the server, its CA and
     `hydra ci token`, which fetches each job's own OIDC token. `validate.py` refuses it if it ever
     carries a credential.
   - The listed users are CI's only identities: there is no ServiceAccount and no long-lived token
     (`--no-service-account`; `validate.py` renders that way whenever a user is listed). The
     ServiceAccount that preceded them, its token and the `LAB_MGMT_KUBECONFIG` secret were
     deleted in PET-106.

   `render` changes nothing when the committed file is current; `git diff` should show nothing
   before you run `init`.

   **The first `init` against objects applied earlier with `kubectl apply`** (hydra-mgmt's, before
   PET-104) needs `--force-conflicts` added to that `init` line. `kubectl` owns fields of the
   policy, and without the flag `init` refuses and names it. Later runs do not need it.

   `init` does the following, stopping at the first failure:
   - checks that the environment exists and has a branch policy;
   - checks that the kubeconfig reaches hydra-mgmt itself;
   - lists the objects and asks before applying them;
   - applies the namespaces, then the bindings shrunk to the subjects already bound and still
     rendered (a dropped identity loses its rights before the policy stops matching it), then the
     rest, policy first;
   - for each `--user`, proves the policy is enforced for that username before binding its rights,
     then binds them, then checks again; it writes `ci/hydra-mgmt.kubeconfig`;
   - warns if an old ServiceAccount is still there: its token would still authenticate.

   The kubeconfig's server is hydra-mgmt's `controlPlaneEndpoint`, the address the runner reaches
   through the route.
3. **Read what it printed.** That covers the network path and the proving PR (step 5), and any
   `hydra-ci` Role left in a namespace no cluster uses any more.
4. **Check the identity's rights** (as an admin, read-only):

   ```bash
   kubectl --kubeconfig <management admin kubeconfig> auth can-i --list -n default \
     --as github:repo:Petatron/hydra-gitops:environment:lab-deploy --as-group system:authenticated
   ```

5. **Prove it:** open a PR that changes nothing a cluster would notice (a comment in a `hydra.yaml`).
   It should get a plan comment saying "No changes" for that cluster. Merging it records "no changes"
   and applies nothing.

## Changing the machinery

The apply job runs on a push to `main`, so GitHub runs the workflow **as merged**, in the
`lab-deploy` environment, whose jobs' OIDC tokens hydra-mgmt trusts. A change to the workflow, `scripts/ci/`, `ci/` or any other workflow (which
can name `lab-deploy` too) is therefore deploy code with the token's rights, and the plan comment
does not review it:

- review such a PR as code, line by line; the green `hydra/plan` check says nothing about it;
- keep it apart from `hydra.yaml` changes. A PR that mixes them gets `hydra/plan` = `failure`, and
  its plans are not recorded, so merging it applies nothing. Note that this check is enforced by
  the code on `main` at planning time; a merged change to the machinery can remove it, which is
  why the review is what counts;
- the control GitHub enforces whatever the merged code says is **required reviewers on the
  `lab-deploy` environment**: then no job, rewritten or not, runs in that environment (and so gets
  a token hydra-mgmt trusts) without a person approving the run. It is off today, because it makes
  every plan wait for approval as well (plan needs the same token). Branch protection on `main` (one approving review) is the gate instead.

## Operating it

| Situation | What to do |
|---|---|
| A PR's plans were **not recorded** (too long, or the machinery changed too) | Merging applies nothing. Apply by hand after merging, or split the PR |
| A cluster is **blocked** after merge | The run says why. Check `hydra cluster plan` locally. Then either apply by hand, or open a follow-up PR: it gets a fresh plan, and merging it applies that plan. Later runs report the block again until it is resolved |
| Two PRs for **one cluster** merged close together | The cluster is checked against the newer PR's plan. If that plan predates the first apply, it no longer matches and the cluster is blocked. Open a follow-up PR, or apply by hand |
| An apply **failed** | The run has hydra's output. Fix the cause, then apply by hand or open a follow-up PR. A plan is attempted at most once (`hydra/apply/<cluster>` on the PR's head), so re-running the run does not retry it; that is intended. Applying by hand is always safe to repeat |
| A change was **rolled back by hand** | Later runs block the cluster instead of re-applying the old PR's plan: it was applied once already. Merge a revert to make `main` match, or apply by hand |
| **Add a cluster** | In one PR, add `clusters/<name>/hydra.yaml` and re-render `ci/hydra-mgmt-access.yaml` with setup step 2's `render` line. Its `-f` list is built from every `clusters/*/hydra.yaml`, so the new file is included; validation fails until you do, and prints the command. The PR touches `ci/`, so merging it applies nothing. After merging, run setup step 2's `init` line from `main` (same `-f` set) to apply the new access: the cluster's Secret names, and its entry in `hydra-ci-guard` (listed clusters, endpoints and credentials Secrets), without which the guard refuses every write to it. Then open a follow-up PR, or apply by hand, to deploy the cluster |
| **Move hydra-mgmt's control-plane address** (or rotate its cluster CA) | The policy's protected address, and the server in `ci/hydra-mgmt.kubeconfig`, come from `clusters/hydra-mgmt/hydra.yaml`. Re-render `ci/hydra-mgmt-access.yaml` in the same PR (validation fails until you do, and refuses a kubeconfig whose server is not the new address). After hydra-mgmt is applied, run `hydra ci init` and commit the `ci/hydra-mgmt.kubeconfig` it writes; the workflow reads no secret. Until then, a workload cluster could claim the new address, and CI cannot reach hydra-mgmt |
| A **machinery** PR merged while `hydra.yaml` PRs were open | Their plans are no longer applied (they were made by the old code). Push to each, or close and reopen it, to plan again |
| A PR changes a **workload** cluster's **Cilium** (hydra-wl0: `ciliumVersion` or its values) | **Merge as usual, then verify by hand.** This is the standing procedure (PET-105), not a stopgap: the runner reaches only the management API, never a workload cluster's. Since hydra v0.7.0 (PET-103), an apply that changes the CNI waits for Cilium's agents and operator to roll out, read through the workload cluster's own API. So the merge's CI apply **does apply the change**, and then fails with `cannot verify the CNI's rollout`; that failure is expected. It comes once the cluster is Available and Cluster API Add-on Provider Helm reports the release applied, and the workload API has stayed unreadable for two more minutes. It also sets `hydra.io/cni-rollout-pending` on the cluster's Cilium HelmChartProxy, on the management cluster. **While that annotation is there, every later apply of that cluster fails the same way, CI or not, even one that does not touch Cilium.** Then, from a host that routes to that cluster's API (not through `--bastion`, whose tunnel reaches only the management API), run `hydra cluster apply -f clusters/<cluster>/hydra.yaml --management-kubeconfig <management kubeconfig>` with the pinned hydra. It waits for the rollout, and removes the annotation once it sees the rollout complete; `hydra cluster status` from there shows progress. Only if the rollout was checked another way, remove the annotation by hand on the management cluster: `kubectl --kubeconfig <management kubeconfig> -n default annotate helmchartproxy <cluster>-cilium hydra.io/cni-rollout-pending-`. **A hydra pin bump can start this too:** when the new hydra renders different Cilium values (hydra#38 adds `rollOutCiliumPods`), the first apply of each cluster after the bump changes the CNI, even with no `hydra.yaml` change. An apply that does not change the CNI, of a cluster with no annotation, reports "CNI ready (rollout unverified)" and succeeds |
| A PR changes **hydra-mgmt's Cilium** | As for any hydra-mgmt change: CI only plans it, and the admission policy refuses CI's writes, so nothing is applied and no annotation is set. After merging, take the etcd backup, then run `hydra cluster apply` by hand. hydra-mgmt manages itself, so that apply reads its own rollout through the management connection, and `--bastion` works for it |
| **Pause** deploys | Disable the workflow (Actions → hydra deploy → Disable). PRs still validate |
| **Upgrade hydra** | Bump the pin in `scripts/ci/install-tools.sh` and `tool-checksums.txt`; both workflows use it |

Each plan shows up as a `lab-deploy` deployment on the PR. That is GitHub recording which
environment the job used, not a deploy.

## Rotating credentials

- **The token user has nothing to rotate:** each job's token lives minutes. To revoke it, render
  without that `--user` and run `init` (its bindings shrink before the policy narrows). To shut
  every token out at once, remove the authenticator from `clusters/hydra-mgmt/hydra.yaml` and
  apply hydra-mgmt by hand.
- **Tailscale:** the federated identity has no secret. Revoking it in the Tailscale admin console
  stops every run from reaching the lab.
