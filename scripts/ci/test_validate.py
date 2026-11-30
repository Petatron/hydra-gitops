"""Black-box acceptance checks: each broken fixture must fail the real CLI."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml

VALIDATOR = Path(__file__).with_name("validate.py")


def pod(image="busybox:1.37.0"):
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "test"},
            "spec": {"containers": [{"name": "test", "image": image}]}}


# Where tests put an Application, and the cluster-owned directory it points
# at by default: since PET-95 an Application lives only in a cluster's tree.
APP_FILE = "clusters/test/apps/test.yaml"


def app(path="clusters/test/apps"):
    return {"apiVersion": "argoproj.io/v1alpha1", "kind": "Application",
            "metadata": {"name": "test"}, "spec": {"project": "default",
            "source": {"repoURL": "https://github.com/Petatron/hydra-gitops.git",
                       "targetRevision": "main", "path": path},
            "destination": {"server": "https://kubernetes.default.svc", "namespace": "default"}}}


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.write("workloads/pod.yaml", pod())

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else yaml.safe_dump(content))

    def run_validation(self, expected=None):
        result = subprocess.run([sys.executable, str(VALIDATOR), str(self.root)],
                                capture_output=True, text=True)
        output = result.stdout + result.stderr
        if expected is None:
            self.assertEqual(result.returncode, 0, output)
        else:
            self.assertNotEqual(result.returncode, 0, output)
            self.assertIn(expected, output)

    def test_non_image_repository_fields_are_allowed(self):
        for extra in [{}, {"tag": "latest"}, {"digest": "not-an-image-digest"}]:
            with self.subTest(extra=extra):
                self.write("config.yaml", {"apiVersion": "v1", "kind": "ConfigMap",
                           "metadata": {"name": "config"},
                           "data": {"repository": "https://github.com/example/config", **extra}})
                self.run_validation()

    def test_nested_object_references_are_not_resources(self):
        self.write("hpa.yaml", {"apiVersion": "autoscaling/v2", "kind": "HorizontalPodAutoscaler",
                   "metadata": {"name": "test"}, "spec": {
                       "scaleTargetRef": {"apiVersion": "apps/v1", "kind": "Deployment", "name": "test"},
                       "minReplicas": 1, "maxReplicas": 3}})
        self.run_validation()

    def test_nested_references_still_use_parent_schema(self):
        self.write("hpa.yaml", {"apiVersion": "autoscaling/v2", "kind": "HorizontalPodAutoscaler",
                   "metadata": {"name": "test"}, "spec": {
                       "scaleTargetRef": {"apiVersion": "apps/v1", "kind": "Deployment", "name": 123},
                       "maxReplicas": 3}})
        self.run_validation("Kubernetes schema validation failed")

    def test_container_tags_cannot_override_unpinned_image(self):
        resource = pod("busybox")
        resource["spec"]["containers"][0]["tag"] = "1.37.0"
        self.write("workloads/pod.yaml", resource)
        self.run_validation("image must have an explicit")

    def test_multisource_helm_repository_context(self):
        resource = app()
        source = resource["spec"].pop("source")
        source.pop("path")
        source["chart"] = "example"
        source["helm"] = {"valuesObject": {"controller": {"repository": "example/app"}}}
        resource["spec"]["sources"] = [source]
        self.write(APP_FILE, resource)
        self.run_validation("image repository override requires")
        source["helm"]["valuesObject"]["controller"]["tag"] = "1.2.3"
        self.write(APP_FILE, resource)
        self.run_validation()

    def test_valid_native_and_crd_resources(self):
        self.write(APP_FILE, app())
        self.write("pool.yaml", {"apiVersion": "metallb.io/v1beta1", "kind": "IPAddressPool",
                   "metadata": {"name": "test"}, "spec": {"addresses": ["192.0.2.1-192.0.2.5"]}})
        self.write("cilium.yaml", {"apiVersion": "cilium.io/v2", "kind": "CiliumNetworkPolicy",
                   "metadata": {"name": "test"}, "spec": {"endpointSelector": {}, "ingress": [{}]}})
        self.write("cluster.yaml", {"apiVersion": "cluster.x-k8s.io/v1beta2", "kind": "Cluster",
                   "metadata": {"name": "test"},
                   "spec": {"controlPlaneEndpoint": {"host": "192.0.2.10", "port": 6443}}})
        self.write("hydra.yaml", {"apiVersion": "infrastructure.cluster.x-k8s.io/v1alpha1",
                   "kind": "HydraCluster", "metadata": {"name": "test"},
                   "spec": {"controlPlaneEndpoint": {"host": "192.0.2.10", "port": 6443}}})
        self.run_validation()

    def test_valid_hydra_machine_schemas(self):
        machine = {"vcpus": 2, "memory": "1Gi", "diskSize": "10Gi"}
        for kind, spec in [("HydraMachine", machine), ("HydraMachineTemplate", {"template": {"spec": machine}})]:
            self.write(f"{kind}.yaml", {"apiVersion": "infrastructure.cluster.x-k8s.io/v1alpha1",
                       "kind": kind, "metadata": {"name": "test"}, "spec": spec})
        self.run_validation()

    def test_invalid_hydra_machine_schemas(self):
        machine = {"vcpus": "invalid", "memory": "1Gi", "diskSize": "10Gi"}
        for kind, spec in [("HydraMachine", machine), ("HydraMachineTemplate", {"template": {"spec": machine}})]:
            with self.subTest(kind=kind):
                self.write("invalid-hydra.yaml", {"apiVersion": "infrastructure.cluster.x-k8s.io/v1alpha1",
                           "kind": kind, "metadata": {"name": "test"}, "spec": spec})
                self.run_validation("Kubernetes schema validation failed")

    def hydra_config(self, **network):
        return {"apiVersion": "hydra.io/v1alpha1", "kind": "ClusterConfig",
                "metadata": {"name": "c"}, "spec": {"kubernetesVersion": "v1.35.3",
                "storagePool": "p", "image": {"name": "i.img"},
                "network": {"controlPlaneEndpoint": "192.0.2.10", "bridges": ["br0"], **network},
                "controlPlane": {"replicas": 1, "vcpus": 2, "memory": "4Gi", "diskSize": "20Gi"}}}

    def test_hydra_cluster_config_renders(self):
        self.write("clusters/c/hydra.yaml", self.hydra_config(cni="external"))
        self.run_validation()

    def test_invalid_hydra_cluster_config(self):
        # cni: external with an MTU is refused by hydra's own validation.
        self.write("clusters/c/hydra.yaml", self.hydra_config(cni="external", mtu=1500))
        self.run_validation("hydra cluster render failed")

    def test_unknown_hydra_config_field(self):
        self.write("clusters/c/hydra.yaml", self.hydra_config(notAField=True))
        self.run_validation("hydra cluster render failed")

    def test_hydra_cluster_config_must_be_alone(self):
        self.write("clusters/c/hydra.yaml", yaml.safe_dump(self.hydra_config()) + "---\n" + yaml.safe_dump(pod()))
        self.run_validation("must be the only document")

    def mgmt_config(self):
        return {"apiVersion": "hydra.io/v1alpha1", "kind": "ClusterConfig",
                "metadata": {"name": "hydra-mgmt"},
                "spec": {"storagePool": "p", "image": {"name": "i"},
                         "network": {"controlPlaneEndpoint": "10.0.0.5", "bridges": ["br0"], "cni": "external"}}}

    def render_access(self):
        files = sorted(str(p.relative_to(self.root)) for p in self.root.glob("clusters/*/hydra.yaml"))
        command = ["hydra", "ci", "render", "--management", "clusters/hydra-mgmt/hydra.yaml"]
        for f in files:
            command += ["-f", f]
        return subprocess.run(command, cwd=self.root, capture_output=True, text=True, check=True).stdout

    def test_ci_access_matches_a_fresh_render(self):
        self.write("clusters/hydra-mgmt/hydra.yaml", self.mgmt_config())
        self.write("clusters/c/hydra.yaml", self.hydra_config(cni="external"))
        self.write("ci/hydra-mgmt-access.yaml", self.render_access())
        self.run_validation()

    def test_stale_ci_access_is_refused(self):
        self.write("clusters/hydra-mgmt/hydra.yaml", self.mgmt_config())
        self.write("ci/hydra-mgmt-access.yaml", self.render_access())
        # A cluster added without rendering the access again: its Secrets are
        # not granted, so its first apply would fail part way.
        self.write("clusters/c/hydra.yaml", self.hydra_config(cni="external"))
        self.run_validation("differs from a fresh render")

    def test_ci_access_without_its_management_cluster_is_refused(self):
        self.write("clusters/hydra-mgmt/hydra.yaml", self.mgmt_config())
        self.write("ci/hydra-mgmt-access.yaml", self.render_access())
        (self.root / "clusters/hydra-mgmt/hydra.yaml").unlink()
        self.run_validation("present, but clusters/hydra-mgmt/hydra.yaml is not")

    def test_ignored_cluster_files_are_not_rendered(self):
        # A gitignored scratch hydra.yaml is outside validation's file set, so
        # the access check must not render it either.
        self.write("clusters/hydra-mgmt/hydra.yaml", self.mgmt_config())
        self.write("ci/hydra-mgmt-access.yaml", self.render_access())
        self.write(".gitignore", "clusters/scratch/\n")
        self.write("clusters/scratch/hydra.yaml", self.hydra_config(cni="external"))
        self.run_validation()

    def oidc_mgmt_config(self):
        cfg = self.mgmt_config()
        cfg["spec"]["controlPlane"] = {"authentication": {"jwt": [{
            "issuer": "https://token.actions.githubusercontent.com", "usernamePrefix": "github:",
            "requiredClaims": {"repository_id": "1", "repository_owner_id": "2",
                               "job_workflow_ref": "o/r/.github/workflows/d.yaml@refs/heads/main",
                               "workflow_ref": "o/r/.github/workflows/d.yaml@refs/heads/main",
                               "environment": "e"}}]}}
        return cfg

    USER = "github:repo:o/r:environment:e"

    def exec_kubeconfig(self, **user):
        return {"apiVersion": "v1", "kind": "Config", "current-context": "c",
                "clusters": [{"name": "m", "cluster": {"server": "https://10.0.0.5:6443",
                                                         "certificate-authority-data": "Q0E="}}],
                "contexts": [{"name": "c", "context": {"cluster": "m", "user": "u"}}],
                "users": [{"name": "u", "user": user or {"exec": {
                    "apiVersion": "client.authentication.k8s.io/v1", "command": "hydra",
                    "args": ["ci", "token", "--audience", "hydra:hydra-mgmt"], "interactiveMode": "Never"}}}]}

    def render_access_users(self):
        files = sorted(str(p.relative_to(self.root)) for p in self.root.glob("clusters/*/hydra.yaml"))
        command = ["hydra", "ci", "render", "--management", "clusters/hydra-mgmt/hydra.yaml", "--user", self.USER,
                   "--no-service-account"]
        for f in files:
            command += ["-f", f]
        return subprocess.run(command, cwd=self.root, capture_output=True, text=True, check=True).stdout

    def with_token_user(self, kubeconfig=None):
        self.write("clusters/hydra-mgmt/hydra.yaml", self.oidc_mgmt_config())
        self.write("ci/hydra-mgmt-users", "# CI's token users\n" + self.USER + "\n")
        self.write("ci/hydra-mgmt-access.yaml", self.render_access_users())
        if kubeconfig is not None:
            self.write("ci/hydra-mgmt.kubeconfig", kubeconfig)

    def test_ci_access_with_token_users_and_their_kubeconfig(self):
        self.with_token_user(self.exec_kubeconfig())
        self.run_validation()

    def test_token_users_need_the_kubeconfig(self):
        self.with_token_user()
        self.run_validation("ci/hydra-mgmt.kubeconfig is missing")

    def test_listed_users_leave_no_service_account(self):
        # Rendered with the users but also the ServiceAccount: stale, since
        # listed users are CI's only identities.
        self.with_token_user(self.exec_kubeconfig())
        files = sorted(str(p.relative_to(self.root)) for p in self.root.glob("clusters/*/hydra.yaml"))
        command = ["hydra", "ci", "render", "--management", "clusters/hydra-mgmt/hydra.yaml", "--user", self.USER]
        for f in files:
            command += ["-f", f]
        self.write("ci/hydra-mgmt-access.yaml",
                   subprocess.run(command, cwd=self.root, capture_output=True, text=True, check=True).stdout)
        self.run_validation("differs from a fresh render")

    def test_access_rendered_without_the_users_is_stale(self):
        self.with_token_user(self.exec_kubeconfig())
        self.write("ci/hydra-mgmt-access.yaml", self.render_access())
        self.run_validation("differs from a fresh render")

    def test_committed_kubeconfig_holds_no_credential(self):
        for user, want in (({"token": "abc"}, "carries no credential"),
                           ({"exec": {"command": "sh", "args": ["-c", "x"], "interactiveMode": "Never"}}, "hydra ci token"),
                           ({"exec": {"command": "hydra", "args": ["ci", "token", "--audience", "a"],
                                      "interactiveMode": "Never", "env": [{"name": "X", "value": "y"}]}}, "no env")):
            with self.subTest(want=want):
                self.with_token_user(self.exec_kubeconfig(**user))
                self.run_validation(want)
        insecure = self.exec_kubeconfig()
        insecure["clusters"][0]["cluster"]["insecure-skip-tls-verify"] = True
        self.with_token_user(insecure)
        self.run_validation("exactly server and certificate-authority-data")

    def test_committed_kubeconfig_reaches_only_the_management_cluster(self):
        # The job's token goes wherever the server says: only hydra-mgmt's own
        # endpoint may receive it.
        for server in ("https://10.0.0.6:6443", "https://10.0.0.5.evil.example:6443",
                       "https://x@10.0.0.5:6443", "https://10.0.0.5:6444", "http://10.0.0.5:6443",
                       "https://10.0.0.5:6443/path"):
            with self.subTest(server=server):
                cfg = self.exec_kubeconfig()
                cfg["clusters"][0]["cluster"]["server"] = server
                self.with_token_user(cfg)
                self.run_validation("must be https://10.0.0.5:6443")
        proxied = self.exec_kubeconfig()
        proxied["clusters"][0]["cluster"]["proxy-url"] = "http://proxy.example:3128"
        self.with_token_user(proxied)
        self.run_validation("no proxy-url")

    def test_committed_kubeconfig_requests_an_accepted_audience(self):
        for audience, want in (("hydra:other", "not one the management cluster accepts"),
                               ("", "not one the management cluster accepts")):
            with self.subTest(audience=audience):
                cfg = self.exec_kubeconfig()
                cfg["users"][0]["user"]["exec"]["args"][3] = audience
                self.with_token_user(cfg)
                self.run_validation(want)

    def test_malformed_kubeconfig_is_refused_not_crashed(self):
        for mutate, want in ((lambda c: c.update(users=[None]), "non-empty list of entries"),
                             (lambda c: c.update(clusters=[]), "non-empty list of entries"),
                             (lambda c: c["users"][0]["user"].update(exec="hydra"), "exactly `hydra ci token")):
            with self.subTest(want=want):
                cfg = self.exec_kubeconfig()
                mutate(cfg)
                self.with_token_user(cfg)
                self.run_validation(want)

    def test_kubeconfig_is_checked_even_without_users(self):
        # Emptying the users file must not let a credential in the kubeconfig
        # through: the workflow copies it on every run.
        self.with_token_user(self.exec_kubeconfig(token="abc"))
        self.write("ci/hydra-mgmt-users", "# none\n")
        self.write("ci/hydra-mgmt-access.yaml", self.render_access_oidc_no_users())
        self.run_validation("carries no credential")

    def render_access_oidc_no_users(self):
        files = sorted(str(p.relative_to(self.root)) for p in self.root.glob("clusters/*/hydra.yaml"))
        command = ["hydra", "ci", "render", "--management", "clusters/hydra-mgmt/hydra.yaml"]
        for f in files:
            command += ["-f", f]
        return subprocess.run(command, cwd=self.root, capture_output=True, text=True, check=True).stdout

    def test_kubeconfig_without_its_management_cluster_is_refused(self):
        self.write("ci/hydra-mgmt.kubeconfig", self.exec_kubeconfig())
        self.run_validation("present, but clusters/hydra-mgmt/hydra.yaml is not")

    def test_missing_ci_access_is_refused(self):
        self.write("clusters/hydra-mgmt/hydra.yaml", self.mgmt_config())
        self.run_validation("differs from a fresh render")

    def test_invalid_yaml(self):
        self.write("broken.yaml", "spec: [unterminated")
        self.run_validation("YAML parse failed")

    def test_duplicate_yaml_key(self):
        self.write("broken.yml", "kind: Pod\nkind: Secret\n")
        self.run_validation("YAML parse failed")

    def test_yaml_merge_keys_and_explicit_override(self):
        self.write("merged.yaml", """apiVersion: v1
kind: ConfigMap
metadata:
  name: test
data:
  <<: [&first {mode: first, added: inherited}, {mode: second}]
  mode: override
""")
        self.run_validation()

    def test_duplicate_key_inside_merged_anchor(self):
        self.write("merged.yaml", "data:\n  <<: &base {mode: first, mode: second}\n")
        self.run_validation("YAML parse failed")

    def test_merge_keys_do_not_hide_explicit_duplicates(self):
        self.write("merged.yaml", "data:\n  <<: &base {mode: inherited}\n  mode: first\n  mode: second\n")
        self.run_validation("YAML parse failed")

    def test_yaml_dates_are_strings(self):
        self.write("dates.yaml", """apiVersion: v1
kind: ConfigMap
metadata:
  name: test
  creationTimestamp: 2026-01-01T00:00:00Z
data:
  day: 2026-01-01
""")
        self.run_validation()

    def test_invalid_kubernetes_schema(self):
        resource = pod()
        resource["spec"]["containers"][0]["ports"] = "wrong-type"
        self.write("broken.yaml", resource)
        self.run_validation("Kubernetes schema validation failed")

    def test_incomplete_resource_identity(self):
        resource = pod()
        del resource["apiVersion"]
        self.write("bad.yaml", resource)
        self.run_validation("resource must have both apiVersion and kind")

    def test_invalid_application_schema(self):
        # A schema violation the policy checks do not intercept, so this still
        # exercises kubeconform rather than an earlier guard.
        resource = app()
        resource["spec"]["project"] = 42
        self.write("clusters/test/apps/broken.yaml", resource)
        self.run_validation("Kubernetes schema validation failed")

    def test_application_spec_must_be_a_mapping(self):
        resource = app()
        resource["spec"] = "oops"
        self.write("clusters/test/apps/broken.yaml", resource)
        self.run_validation("Application spec must be a mapping")

    def test_application_source_must_be_a_mapping(self):
        resource = app()
        resource["spec"]["source"] = "oops"
        self.write("clusters/test/apps/broken.yaml", resource)
        self.run_validation("Application source must be a mapping")

    def test_multisource_entry_must_be_a_mapping(self):
        resource = app()
        del resource["spec"]["source"]
        resource["spec"]["sources"] = ["oops"]
        self.write("clusters/test/apps/broken.yaml", resource)
        self.run_validation("Application source must be a mapping")

    def test_destination_must_be_a_mapping(self):
        resource = app()
        resource["spec"]["destination"] = 42
        self.write("clusters/test/apps/broken.yaml", resource)
        self.run_validation("Application destination must be a mapping")

    def test_destination_cannot_target_another_cluster(self):
        resource = app()
        resource["spec"]["destination"] = {"server": "https://192.168.16.10:6443", "namespace": "default"}
        self.write("clusters/test/apps/broken.yaml", resource)
        self.run_validation("destination.server must be")

    def test_destination_cannot_name_a_registered_cluster(self):
        resource = app()
        resource["spec"]["destination"] = {"name": "management", "namespace": "default"}
        self.write("clusters/test/apps/broken.yaml", resource)
        self.run_validation("destination.name must be")

    def test_destination_cannot_set_both_server_and_name(self):
        resource = app()
        resource["spec"]["destination"] = {"server": "https://kubernetes.default.svc",
                                           "name": "in-cluster", "namespace": "default"}
        self.write("clusters/test/apps/broken.yaml", resource)
        self.run_validation("only one of server or name")

    def test_destination_is_required(self):
        resource = app()
        del resource["spec"]["destination"]
        self.write("clusters/test/apps/broken.yaml", resource)
        self.run_validation("Application destination must be a mapping")

    def test_in_cluster_destinations_are_accepted(self):
        by_server = app()
        self.write("clusters/test/apps/by-server.yaml", by_server)
        by_name = app()
        by_name["metadata"]["name"] = "by-name"
        by_name["spec"]["destination"] = {"name": "in-cluster", "namespace": "default"}
        self.write("clusters/test/apps/by-name.yaml", by_name)
        self.run_validation()

    def test_binary_tagged_scalar_is_rejected_cleanly(self):
        self.write("cm.yaml", "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: x\n"
                              "binaryData:\n  blob: !!binary |\n    aGVsbG8=\n")
        self.run_validation("Kubernetes YAML cannot carry")

    def test_explicit_timestamp_tag_is_rejected_cleanly(self):
        # The implicit timestamp resolver is stripped so bare dates stay strings;
        # an explicit tag bypasses that and must still fail as a validation error.
        self.write("cm.yaml", "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: x\n"
                              "data:\n  when: !!timestamp 2026-01-01\n")
        self.run_validation("Kubernetes YAML cannot carry")

    def test_embedded_manifest_key_suffix_is_case_insensitive(self):
        self.write("cm.yaml", {"apiVersion": "v1", "kind": "ConfigMap",
                               "metadata": {"name": "x"},
                               "data": {"helperPod.YAML": yaml.safe_dump(pod(image="busybox"))}})
        self.run_validation("image must have an explicit non-latest tag")

    def test_unknown_schema_fails_closed(self):
        self.write("unknown.yaml", {"apiVersion": "unknown.example/v1", "kind": "Unknown",
                                   "metadata": {"name": "test"}})
        self.run_validation("Kubernetes schema validation failed")

    def test_invalid_custom_resource_schemas(self):
        cases = [
            ("cilium.io/v2", "CiliumNetworkPolicy", {"endpointSelector": 42, "ingress": [{}]}),
            ("metallb.io/v1beta1", "IPAddressPool", {"addresses": 42}),
            ("cluster.x-k8s.io/v1beta2", "Cluster", {"controlPlaneEndpoint": {"port": "bad"}}),
            ("infrastructure.cluster.x-k8s.io/v1alpha1", "HydraCluster",
             {"controlPlaneEndpoint": {"host": "192.0.2.10", "port": "bad"}}),
        ]
        for api, kind, spec in cases:
            with self.subTest(kind=kind):
                self.write("bad-crd.yaml", {"apiVersion": api, "kind": kind,
                           "metadata": {"name": "test"}, "spec": spec})
                self.run_validation("Kubernetes schema validation failed")

    def test_missing_application_path(self):
        self.write(APP_FILE, app("typo"))
        self.run_validation("Application path is not an existing directory")

    def test_missing_multisource_path(self):
        resource = app()
        resource["spec"]["sources"] = [resource["spec"].pop("source"), app("missing")["spec"]["source"]]
        self.write(APP_FILE, resource)
        self.run_validation("Application path is not an existing directory")

    def test_file_is_not_an_application_directory(self):
        self.write(APP_FILE, app("workloads/pod.yaml"))
        self.run_validation("Application path is not an existing directory")

    def test_git_source_must_be_this_repository(self):
        for url in ["https://github.com/example/other.git", "https://github.com/Petatron/hydra-gitops-extra",
                    "https://github.com.evil.example/Petatron/hydra-gitops.git", None]:
            with self.subTest(url=url):
                resource = app()
                resource["spec"]["source"]["repoURL"] = url
                self.write(APP_FILE, resource)
                self.run_validation("requires this repository's repoURL")

    def test_supported_self_repository_urls(self):
        for url in ["https://github.com/Petatron/hydra-gitops", "https://github.com/Petatron/hydra-gitops.git",
                    "git@github.com:Petatron/hydra-gitops.git", "ssh://git@github.com/Petatron/hydra-gitops.git"]:
            with self.subTest(url=url):
                resource = app()
                resource["spec"]["source"]["repoURL"] = url
                self.write(APP_FILE, resource)
                self.run_validation()

    def test_git_source_must_track_main(self):
        for revision in ["HEAD", "feature", "v1.0.0", "a" * 40, None]:
            with self.subTest(revision=revision):
                resource = app()
                resource["spec"]["source"]["targetRevision"] = revision
                self.write(APP_FILE, resource)
                self.run_validation("requires targetRevision: main")

    def test_multisource_repository_and_revision(self):
        for field, value in [("repoURL", "https://github.com/example/other"), ("targetRevision", "HEAD")]:
            with self.subTest(field=field):
                resource = app()
                other = app()["spec"]["source"]
                other[field] = value
                resource["spec"]["sources"] = [resource["spec"].pop("source"), other]
                self.write(APP_FILE, resource)
                self.run_validation("Git source path requires")

    def test_workload_cannot_reference_home_or_other_cluster(self):
        for target in ["apps", "bootstrap", "infrastructure", "infrastructure/metallb",
                       "clusters/other/apps", "infrastructure/storage-unsafe", "clusters/hydra-wl0/../../apps"]:
            with self.subTest(target=target):
                (self.root / target).mkdir(parents=True, exist_ok=True)
                self.write("clusters/hydra-wl0/apps/bad.yaml", app(target))
                self.run_validation("crosses cluster boundary")

    def test_applications_in_unclassified_trees_are_rejected(self):
        (self.root / "clusters/hydra-wl0/apps").mkdir(parents=True)
        for origin in ["infrastructure/metallb", "infrastructure/storage", "other", ".",
                       "clusters/hydra-wl0/management-cluster"]:
            with self.subTest(origin=origin):
                name = f"{origin}/unexpected.yaml"
                self.write(name, app("clusters/hydra-wl0/apps"))
                self.run_validation("Application is not allowed outside")
                (self.root / name).unlink()

    def test_unclassified_helm_application_is_rejected(self):
        resource = app()
        resource["spec"]["source"] = {"repoURL": "https://helm.cilium.io/", "chart": "cilium",
                                      "targetRevision": "1.19.1"}
        self.write("infrastructure/storage/unexpected.yaml", resource)
        self.run_validation("Application is not allowed outside")

    def test_rendered_application_in_shared_storage_is_rejected(self):
        self.write("infrastructure/storage/pod.yaml", pod())
        resource = app()
        patch = [{"op": "replace", "path": f"/{key}", "value": resource[key]}
                 for key in ["apiVersion", "kind", "spec"]]
        self.write("infrastructure/storage/kustomization.yaml", {"resources": ["pod.yaml"], "patches": [
            {"target": {"kind": "Pod", "name": "test"}, "patch": yaml.safe_dump(patch)}]})
        self.run_validation("Application is not allowed outside")

    def test_retired_home_tree_is_rejected(self):
        # PET-95 retired bootstrap/ and top-level apps/: an Application there
        # is refused wherever it points.
        (self.root / "clusters/hydra-wl0/apps").mkdir(parents=True)
        (self.root / "infrastructure/storage").mkdir(parents=True)
        for origin in ["apps", "bootstrap"]:
            for target in ["clusters/hydra-wl0/apps", "infrastructure/storage"]:
                with self.subTest(origin=origin, target=target):
                    self.write(f"{origin}/bad.yaml", app(target))
                    self.run_validation("Application is not allowed outside")
                    (self.root / origin / "bad.yaml").unlink()

    def test_workload_own_and_shared_storage_paths_allowed(self):
        for target in ["clusters/hydra-wl0/apps", "infrastructure/storage", "infrastructure/storage/nested"]:
            with self.subTest(target=target):
                (self.root / target).mkdir(parents=True, exist_ok=True)
                self.write("clusters/hydra-wl0/root-app.yaml", app(target))
                self.run_validation()

    def test_symlink_cannot_cross_cluster_boundary(self):
        (self.root / "apps").mkdir()
        (self.root / "clusters/hydra-wl0").mkdir(parents=True)
        (self.root / "clusters/hydra-wl0/alias").symlink_to(self.root / "apps", target_is_directory=True)
        self.write("clusters/hydra-wl0/root-app.yaml", app("clusters/hydra-wl0/alias"))
        self.run_validation("repository symlinks are not allowed")

    def test_manifest_symlinks_cannot_import_management_resources(self):
        self.write("clusters/hydra-wl0/management-cluster/rbac.yaml", {
            "apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRole",
            "metadata": {"name": "management-only"}, "rules": []})
        directory = self.root / "infrastructure/storage"
        directory.mkdir(parents=True)
        for name in ["rbac.yaml", "rbac.yml", "rbac.json", "Kustomization", "extensionless"]:
            with self.subTest(name=name):
                link = directory / name
                link.symlink_to("../../clusters/hydra-wl0/management-cluster/rbac.yaml")
                subprocess.run(["git", "add", str(link)], cwd=self.root, check=True)
                self.run_validation("repository symlinks are not allowed")
                link.unlink()

    def test_dangling_manifest_symlink_is_rejected(self):
        link = self.root / "broken.yaml"
        link.symlink_to("missing.yaml")
        subprocess.run(["git", "add", str(link)], cwd=self.root, check=True)
        self.run_validation("repository symlinks are not allowed")

    def test_management_named_checkout_parent_is_allowed(self):
        checkout = self.root / "management-cluster/checkout"
        checkout.mkdir(parents=True)
        for name in [".git", "workloads"]:
            (self.root / name).rename(checkout / name)
        self.root = checkout
        self.write(APP_FILE, app())
        self.run_validation()

    def test_rendered_application_keeps_cluster_scope(self):
        (self.root / "apps").mkdir()
        self.write("clusters/hydra-wl0/apps/child.yaml", app("clusters/hydra-wl0/apps"))
        self.write("clusters/hydra-wl0/apps/kustomization.yaml", {"resources": ["child.yaml"], "patches": [
            {"target": {"kind": "Application", "name": "test"},
             "patch": "- op: replace\n  path: /spec/source/path\n  value: apps"}]})
        self.run_validation("crosses cluster boundary")

    def test_path_escape(self):
        self.write(APP_FILE, app("../"))
        self.run_validation("Application path escapes repository")

    def test_management_path(self):
        self.write("clusters/test/management-cluster/rbac.yaml", {"apiVersion": "v1", "kind": "Namespace",
                   "metadata": {"name": "management"}})
        self.write(APP_FILE, app("clusters/test/management-cluster"))
        self.run_validation("must not reference management-cluster/")

    def test_management_ancestor(self):
        self.write("clusters/test/management-cluster/rbac.yaml", "")
        self.write(APP_FILE, app("clusters/test"))
        self.run_validation("contains management-cluster/")

    def test_secret_anywhere_including_json_list(self):
        for field in ["data", "stringData"]:
            with self.subTest(field=field):
                self.write("unusual/location/secret.json", json.dumps({"apiVersion": "v1", "kind": "List",
                           "items": [{"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "test"},
                                      field: {"dummy": "not-a-real-credential"}}]}))
                self.run_validation("Secret must not contain")

    def test_empty_token_secret_is_allowed(self):
        self.write("token.yaml", {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "test",
                   "annotations": {"kubernetes.io/service-account.name": "test"}},
                   "type": "kubernetes.io/service-account-token"})
        self.run_validation()

    def test_secret_payload_keys_must_be_omitted_even_when_empty(self):
        for field in ["data", "stringData"]:
            with self.subTest(field=field):
                self.write("token.yaml", {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "test",
                           "annotations": {"kubernetes.io/service-account.name": "test"}},
                           "type": "kubernetes.io/service-account-token", field: {}})
                self.run_validation("Secret must not contain data or stringData")

    def test_list_items_require_resource_identity(self):
        for item in [{"kind": "Pod"}, {"apiVersion": "v1"}, {}, None, "not-an-object"]:
            with self.subTest(item=item):
                self.write("list.yaml", {"apiVersion": "v1", "kind": "List", "items": [item]})
                self.run_validation("resource must have both apiVersion and kind")

    def test_nested_list_items_require_resource_identity(self):
        self.write("list.yaml", {"apiVersion": "v1", "kind": "List", "items": [
            {"apiVersion": "v1", "kind": "List", "items": [{"kind": "Pod"}]}]})
        self.run_validation("resource must have both apiVersion and kind")

    def test_valid_list_resources_are_checked(self):
        self.write("list.yaml", {"apiVersion": "v1", "kind": "List", "items": [pod()]})
        self.run_validation()

    def test_list_items_must_be_an_array(self):
        self.write("list.yaml", {"apiVersion": "v1", "kind": "List", "items": {}})
        self.run_validation("List.items must be an array")

    def test_floating_images(self):
        for image in ["busybox", "busybox:latest", "registry.example:5000/busybox"]:
            with self.subTest(image=image):
                self.write("bad.yaml", pod(image))
                self.run_validation("image must have an explicit")

    def test_init_and_ephemeral_images(self):
        for field in ["initContainers", "ephemeralContainers"]:
            with self.subTest(field=field):
                resource = pod()
                resource["spec"][field] = [{"name": "debug", "image": "busybox:latest"}]
                self.write("bad.yaml", resource)
                self.run_validation("image must have an explicit")

    def test_digest_image(self):
        self.write("digest.yaml", pod("busybox@sha256:" + "a" * 64))
        self.run_validation()

    def test_noncanonical_image_digests_are_rejected(self):
        for digest in ["A" * 64, "a" * 63 + "F"]:
            with self.subTest(digest=digest):
                self.write("digest.yaml", pod("busybox@sha256:" + digest))
                self.run_validation("image must have an explicit")

    def test_noncanonical_helm_digests_are_rejected(self):
        for as_string in [False, True]:
            for pin in [{"digest": "sha256:" + "A" * 64},
                        {"digest": "sha256:" + "a" * 63 + "F", "tag": "1.2.3"}]:
                for nested in [False, True]:
                    with self.subTest(as_string=as_string, pin=pin, nested=nested):
                        value = {"repository": "example/app", **pin}
                        self.helm_app({"image": value} if nested else value, as_string)
                        self.run_validation("image digest must be lowercase")

    def test_embedded_helper_pod(self):
        self.write("config.yaml", {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "test"},
                   "data": {"helperPod.yaml": yaml.safe_dump(pod("busybox"))}})
        self.run_validation("image must have an explicit")

    def helm_app(self, values, as_string=False):
        resource = app()
        resource["spec"]["source"] = {
            "repoURL": "https://helm.cilium.io/", "chart": "cilium", "targetRevision": "1.19.1",
            "helm": {"values": yaml.safe_dump(values)} if as_string else {"valuesObject": values}}
        self.write(APP_FILE, resource)

    def test_helm_image_mapping_rejects_floating_tags(self):
        for tag in ["latest", "", None]:
            for as_string in [False, True]:
                with self.subTest(tag=tag, as_string=as_string):
                    self.helm_app({"controller": {"image": {"repository": "example/app", "tag": tag}}}, as_string)
                    self.run_validation("image tag/imageTag must be an explicit")

    def test_helm_image_tag_siblings(self):
        for field in ["tag", "imageTag"]:
            with self.subTest(field=field):
                self.helm_app({"controller": {"image": "example/app", field: "latest"}})
                self.run_validation("image tag/imageTag must be an explicit")

    def test_helm_tag_override_without_repository(self):
        self.helm_app({"image": {"tag": "latest"}})
        self.run_validation("image tag/imageTag must be an explicit")

    def test_pinned_helm_images_and_omitted_chart_defaults(self):
        for values in [{"image": {"repository": "example/app", "tag": "1.2.3"}},
                       {"image": "example/app", "imageTag": "1.2.3"},
                       {"image": {"repository": "example/app", "digest": "sha256:" + "a" * 64}}, {}]:
            with self.subTest(values=values):
                self.helm_app(values)
                self.run_validation()

    def test_helm_repository_override_needs_a_pin(self):
        self.helm_app({"image": {"repository": "example/app"}})
        self.run_validation("image repository override requires")

    def test_helm_sibling_repository_override_needs_a_pin(self):
        for as_string in [False, True]:
            for override in [{"repository": "example/app"}, {"repository": "example/app", "digest": "bad"}]:
                with self.subTest(as_string=as_string, override=override):
                    self.helm_app({"controller": override}, as_string)
                    expected = "image digest must be lowercase" if "digest" in override else "image repository override requires"
                    self.run_validation(expected)

    def test_pinned_helm_sibling_repository_overrides(self):
        for pin in [{"tag": "1.2.3"}, {"imageTag": "1.2.3"}, {"digest": "sha256:" + "a" * 64}]:
            with self.subTest(pin=pin):
                self.helm_app({"controller": {"repository": "example/app", **pin}})
                self.run_validation()

    def test_vm_image_objects_are_not_container_images(self):
        self.write("settings.yaml", {"image": {"url": "https://example.com/vm.qcow2", "checksum": "abc"}})
        self.run_validation()

    def test_valid_kustomization(self):
        self.write("workloads/kustomization.yaml", {"resources": ["pod.yaml"]})
        self.run_validation()

    def test_kustomize_group_does_not_exempt_other_resources(self):
        for kind in ["Pod", "Unknown"]:
            with self.subTest(kind=kind):
                self.write("bad.yaml", {"apiVersion": "kustomize.config.k8s.io/v1beta1", "kind": kind,
                           "metadata": {"name": "test"}})
                self.run_validation("Kubernetes schema validation failed")

    def test_kustomization_outside_entrypoint_is_schema_checked(self):
        self.write("bad.yaml", {"apiVersion": "kustomize.config.k8s.io/v1beta1", "kind": "Kustomization",
                   "resources": 42})
        self.run_validation("Kubernetes schema validation failed")

    def test_broken_kustomization(self):
        self.write("workloads/kustomization.yaml", {"resources": ["missing.yaml"]})
        self.run_validation("kustomize build workloads: failed")

    def test_rendered_output_is_checked(self):
        self.write("workloads/kustomization.yaml", {"resources": ["pod.yaml"],
                   "images": [{"name": "busybox", "newTag": "latest"}]})
        self.run_validation("image must have an explicit")

    def test_generated_secret_is_rejected(self):
        self.write("workloads/kustomization.yaml", {"secretGenerator": [
                   {"name": "test", "literals": ["dummy=not-a-real-credential"]}]})
        self.run_validation("Secret must not contain")


if __name__ == "__main__":
    unittest.main()
