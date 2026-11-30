#!/usr/bin/env python3
"""Validate all repository YAML/JSON and rendered Kustomize resources, without a cluster."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import urllib.parse
import sys
import tempfile

import yaml

REPO = Path(__file__).resolve().parents[2]
KUBERNETES_VERSION = "1.35.3"
K8S_SCHEMAS = "07b64c5376535fbbd6fb9910621e1a41f7613c14"
CRD_SCHEMAS = "866b2653a5334db9aed20ad74701e20fd464471b"
KUSTOMIZATIONS = {"kustomization.yaml", "kustomization.yml", "Kustomization"}
# hydra.yaml, the input of the `hydra` CLI (Petatron/hydra). Checked by rendering
# it, which applies the CLI's own strict parsing, defaults and validation.
HYDRA_CLUSTER_CONFIG = ("hydra.io/v1alpha1", "ClusterConfig")
# Argo CD's two spellings for "the cluster this Argo CD runs in".
IN_CLUSTER_SERVER = "https://kubernetes.default.svc"
IN_CLUSTER_NAME = "in-cluster"
TOOL_TIMEOUT = 300
# The CI deploy's access on the management cluster (PET-104) is rendered by
# `hydra ci render` from every clusters/*/hydra.yaml, the management cluster's
# included; the committed copy must equal a fresh render. A person applies it
# (`hydra ci init`), so a stale copy would leave a new cluster's Secrets out of
# CI's reach, or keep a removed one's in it.
CI_MANAGEMENT = "clusters/hydra-mgmt/hydra.yaml"
CI_ACCESS = "ci/hydra-mgmt-access.yaml"
# PET-106: the token users the access binds (one per line, # comments; when
# any is listed, they are CI's only identities, with no ServiceAccount), and
# the kubeconfig CI authenticates with: server, CA and `hydra ci token`, never
# a credential.
CI_USERS = "ci/hydra-mgmt-users"
CI_KUBECONFIG = "ci/hydra-mgmt.kubeconfig"
SHARED_PATHS = (Path("infrastructure/storage"),)
SELF_REPOSITORY = re.compile(
    r"(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)"
    r"Petatron/hydra-gitops(?:\.git)?/?", re.IGNORECASE)


class Invalid(ValueError):
    pass


class UniqueLoader(yaml.SafeLoader):
    """Reject duplicate explicit keys while retaining YAML merge precedence."""

    def flatten_mapping(self, node):
        # Check before flattening: an explicit override of an inherited key is legal.
        # Anchors can be flattened more than once, so inspect each original node once.
        if not getattr(node, "keys_checked", False):
            node.keys_checked = True
            keys = set()
            for key_node, _ in node.value:
                key = "<<" if key_node.tag == "tag:yaml.org,2002:merge" else self.construct_object(key_node)
                if key in keys:
                    raise Invalid("duplicate YAML key")
                keys.add(key)
        super().flatten_mapping(node)


# Kubernetes YAML treats date-like scalars as strings, not Python date objects.
UniqueLoader.yaml_implicit_resolvers = {
    key: [(tag, pattern) for tag, pattern in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def unique_mapping(loader, node, deep=False):
    loader.flatten_mapping(node)
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, unique_mapping)


def parse(text, label):
    try:
        return list(yaml.load_all(text, Loader=UniqueLoader))
    except (yaml.YAMLError, Invalid, TypeError, RecursionError) as error:
        # Do not echo input snippets: the bad input may itself contain a credential.
        raise Invalid(f"{label}: YAML parse failed ({type(error).__name__})") from error


def pinned_image(image):
    if not isinstance(image, str):
        return False
    if "@" in image:
        name, _, digest = image.partition("@")
        return bool(re.fullmatch(r"[^\s@]+", name)) and pinned_digest(digest)
    name, separator, tag = image.rsplit("/", 1)[-1].partition(":")
    return bool(name and separator and pinned_tag(tag))


def pinned_tag(tag):
    return isinstance(tag, str) and tag.lower() != "latest" and bool(re.fullmatch(r"[\w][\w.-]{0,127}", tag, re.ASCII))


def pinned_digest(digest):
    return isinstance(digest, str) and bool(re.fullmatch(r"sha256:[a-f0-9]{64}", digest))


def image_fields(value, label, helm_values=False):
    image = value.get("image")
    if not helm_values:
        if isinstance(image, str) and not pinned_image(image):
            raise Invalid(f"{label}: image must have an explicit non-latest tag or sha256 digest")
        return
    tags = [value[key] for key in ("tag", "imageTag") if key in value]
    if value.get("digest") and ("repository" in value or isinstance(image, str)) and not pinned_digest(value["digest"]):
        raise Invalid(f"{label}: image digest must be lowercase SHA-256 hexadecimal")
    # Common Helm shapes: image: {repository, tag/digest}, or image + imageTag.
    # Do not classify Hydra's structured VM image (url/checksum) as a container image.
    if tags and ("repository" in value or isinstance(image, str)):
        if not all(pinned_tag(tag) for tag in tags):
            raise Invalid(f"{label}: image tag/imageTag must be an explicit non-latest tag")
    elif isinstance(image, str) and not pinned_image(image):
        raise Invalid(f"{label}: image must have an explicit non-latest tag or sha256 digest")
    if isinstance(value.get("repository"), str) and not tags:
        digest = value.get("digest", "")
        if not pinned_digest(digest):
            raise Invalid(f"{label}: image repository override requires a tag or sha256 digest")
    if isinstance(image, dict) and any(key in image for key in ("repository", "tag", "imageTag")):
        image_tags = [image[key] for key in ("tag", "imageTag") if key in image]
        digest = image.get("digest", "")
        if digest and not pinned_digest(digest):
            raise Invalid(f"{label}: image digest must be lowercase SHA-256 hexadecimal")
        if image_tags:
            if not all(pinned_tag(tag) for tag in image_tags):
                raise Invalid(f"{label}: image tag/imageTag must be an explicit non-latest tag")
        elif not pinned_digest(digest):
            raise Invalid(f"{label}: image repository override requires a tag or sha256 digest")


def application_destination(spec, label):
    """Every Application must target the cluster its own Argo CD runs in.

    The path checks below constrain what an Application *reads*; without this
    they say nothing about where it *writes*. An Application in either managed
    tree could otherwise name another registered cluster -- including the
    management cluster, whose resources are deliberately applied by hand -- and
    reconcile into it while passing every source-path rule.
    """
    destination = spec.get("destination")
    if not isinstance(destination, dict):
        raise Invalid(f"{label}: Application destination must be a mapping")
    server, name = destination.get("server"), destination.get("name")
    if server is not None and name is not None:
        raise Invalid(f"{label}: Application destination must set only one of server or name")
    if server is None and name is None:
        raise Invalid(f"{label}: Application destination must set server or name")
    if server is not None and (not isinstance(server, str) or server.rstrip("/") != IN_CLUSTER_SERVER):
        raise Invalid(f"{label}: Application destination.server must be {IN_CLUSTER_SERVER}")
    if name is not None and name != IN_CLUSTER_NAME:
        raise Invalid(f"{label}: Application destination.name must be {IN_CLUSTER_NAME}")


def application_paths(resource, root, label, origin):
    workload = len(origin.parts) >= 2 and origin.parts[0] == "clusters" and (
        len(origin.parts) >= 3 or (root / origin).is_dir())
    home = bool(origin.parts) and origin.parts[0] in {"apps", "bootstrap"}
    if not (workload or home) or "management-cluster" in origin.parts:
        raise Invalid(f"{label}: Application is not allowed outside home/cluster Application trees")
    spec = resource.get("spec")
    if not isinstance(spec, dict):
        raise Invalid(f"{label}: Application spec must be a mapping")
    application_destination(spec, label)
    sources = list(spec.get("sources") or [])
    if spec.get("source"):
        sources.append(spec["source"])
    for source in sources:
        # Guard before every .get(): a scalar here used to surface as an
        # AttributeError traceback rather than a validation failure.
        if not isinstance(source, dict):
            raise Invalid(f"{label}: Application source must be a mapping")
        helm = source.get("helm") or {}
        if isinstance(helm.get("values"), str):
            for values in parse(helm["values"], f"{label}:helm.values"):
                inspect(values, root, f"{label}:helm.values", [], origin, helm_values=True)
        if "path" not in source:
            continue  # Helm chart sources and values-only refs have no local path.
        if not isinstance(source.get("repoURL"), str) or not SELF_REPOSITORY.fullmatch(source["repoURL"]):
            raise Invalid(f"{label}: Git source path requires this repository's repoURL")
        if source.get("targetRevision") != "main":
            raise Invalid(f"{label}: Git source path requires targetRevision: main")
        path = source["path"]
        if not isinstance(path, str) or not path:
            raise Invalid(f"{label}: Application path must be nonempty")
        resolved = (root / path).resolve()
        if Path(path).is_absolute() or not resolved.is_relative_to(root):
            raise Invalid(f"{label}: Application path escapes repository")
        target = resolved.relative_to(root)
        if "management-cluster" in Path(path).parts or "management-cluster" in target.parts:
            raise Invalid(f"{label}: Application must not reference management-cluster/")
        if not resolved.is_dir():
            raise Invalid(f"{label}: Application path is not an existing directory: {path}")
        # Also prevent pointing at an ancestor that could sweep management RBAC in.
        if any(p.is_dir() for p in resolved.rglob("management-cluster")):
            raise Invalid(f"{label}: Application path contains management-cluster/")
        if workload:
            allowed = (Path(*origin.parts[:2]), *SHARED_PATHS)
            if not any(target.is_relative_to(prefix) for prefix in allowed):
                raise Invalid(f"{label}: Application path crosses cluster boundary: {path}")
        elif home:
            if target == Path(".") or target.is_relative_to("clusters"):
                raise Invalid(f"{label}: home Application path crosses cluster boundary: {path}")


def inspect_document(value, root, label, resources, origin, ancestors=None, require_identity=False):
    if require_identity or isinstance(value, dict) and ("kind" in value or "apiVersion" in value):
        if not isinstance(value, dict) or not isinstance(value.get("kind"), str) or not isinstance(value.get("apiVersion"), str):
            raise Invalid(f"{label}: resource must have both apiVersion and kind")
    # Only complete documents/List items enter the schema validator. Nested object
    # references are validated as fields of their containing resource.
    if isinstance(value, dict):
        kind, api = value.get("kind"), value.get("apiVersion")
        is_kustomize = origin.name in KUSTOMIZATIONS and (api, kind) in (
            ("kustomize.config.k8s.io/v1beta1", "Kustomization"),
            ("kustomize.config.k8s.io/v1alpha1", "Component"),
        )
        if (api, kind) == HYDRA_CLUSTER_CONFIG:
            # Not a Kubernetes resource: the hydra CLI's own input. kubeconform
            # has no schema for it; _validate renders it with hydra instead.
            return
        if isinstance(kind, str) and isinstance(api, str) and not is_kustomize and (api, kind) != ("v1", "List"):
            resources.append(value)
    inspect(value, root, label, resources, origin, ancestors)


def inspect(value, root, label, resources, origin, ancestors=None, helm_values=False, helm_roots=frozenset()):
    helm_values = helm_values or id(value) in helm_roots
    ancestors = set() if ancestors is None else ancestors
    if not isinstance(value, (dict, list)):
        return
    if id(value) in ancestors:
        raise Invalid(f"{label}: recursive YAML alias")
    ancestors = ancestors | {id(value)}
    if isinstance(value, list):
        for item in value:
            inspect(item, root, label, resources, origin, ancestors, helm_values, helm_roots)
        return
    kind = value.get("kind")
    api = value.get("apiVersion")
    if kind == "Secret" and ("data" in value or "stringData" in value):
        raise Invalid(f"{label}: Secret must not contain data or stringData")
    if kind == "Application" and value.get("apiVersion", "").startswith("argoproj.io/"):
        application_paths(value, root, label, origin)
        spec = value.get("spec", {})
        # application_paths has already rejected non-mapping spec/sources; the
        # isinstance filter keeps this independently safe if that order changes.
        sources = [source for source in (spec.get("source") or {}, *(spec.get("sources") or []))
                   if isinstance(source, dict)]
        # Carry the exact Application values roots through recursive traversal;
        # unrelated repository/tag/digest keys are not Helm image overrides.
        helm_roots = helm_roots | {
            id(source["helm"]["valuesObject"]) for source in sources
            if isinstance(source.get("helm"), dict) and "valuesObject" in source["helm"]
        }
    image_fields(value, label, helm_values)
    if (api, kind) == ("v1", "List"):
        if not isinstance(value.get("items"), list):
            raise Invalid(f"{label}: List.items must be an array of resources")
        for item in value["items"]:
            inspect_document(item, root, label, resources, origin, ancestors, require_identity=True)
    for key, child in value.items():
        if (api, kind) != ("v1", "List") or key != "items":
            inspect(child, root, label, resources, origin, ancestors, helm_values, helm_roots)
    if kind == "ConfigMap":
        for name, content in (value.get("data") or {}).items():
            # Lowercased like the on-disk suffix check: a key spelled
            # helperPod.YAML holds a manifest just as much as helper-pod.yaml.
            if isinstance(content, str) and name.lower().endswith((".yaml", ".yml", ".json")):
                for embedded in parse(content, f"{label}:{name}"):
                    inspect_document(embedded, root, f"{label}:{name}", resources, origin)


def run(command, label):
    """Run an external validator, turning a hang into a named failure.

    Without a timeout a stalled schema fetch or a wedged kustomize consumes the
    whole CI job budget and reports nothing about which file was being checked.
    """
    try:
        return subprocess.run(command, capture_output=True, text=True, check=False, timeout=TOOL_TIMEOUT)
    except subprocess.TimeoutExpired as error:
        raise Invalid(f"{label}: {command[0]} timed out after {TOOL_TIMEOUT}s") from error


def schema_validate(resources, label, cache):
    if not resources:
        return
    with tempfile.TemporaryDirectory(prefix="gitops-schema-") as tmp:
        manifest = Path(tmp) / "resources.json"
        try:
            manifest.write_text("\n---\n".join(json.dumps(r) for r in resources))
        except TypeError as error:
            # PyYAML builds bytes/date/set for !!binary, an explicit !!timestamp
            # and !!set. Stripping the implicit timestamp resolver above keeps
            # bare dates as strings; an explicit tag walks straight past it.
            raise Invalid(f"{label}: resource contains a value Kubernetes YAML cannot carry "
                          f"({error}); avoid !!binary, !!timestamp and !!set") from error
        command = [
            "kubeconform", "-strict", "-summary", "-cache", cache,
            "-kubernetes-version", KUBERNETES_VERSION,
            "-schema-location", str(REPO / "schemas/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"),
            "-schema-location", f"https://raw.githubusercontent.com/yannh/kubernetes-json-schema/{K8S_SCHEMAS}/"
            "{{.NormalizedKubernetesVersion}}-standalone{{.StrictSuffix}}/{{.ResourceKind}}{{.KindSuffix}}.json",
            "-schema-location", f"https://raw.githubusercontent.com/datreeio/CRDs-catalog/{CRD_SCHEMAS}/"
            "{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json",
            str(manifest),
        ]
        result = run(command, label)
        if result.returncode:
            raise Invalid(f"{label}: Kubernetes schema validation failed\n{result.stdout}{result.stderr}")
        print(f"{label}: {result.stdout.strip()}")


def hydra_validate(path, documents, label):
    """Check a hydra.yaml by rendering it with the pinned hydra CLI."""
    configs = [d for d in documents if isinstance(d, dict)
               and (d.get("apiVersion"), d.get("kind")) == HYDRA_CLUSTER_CONFIG]
    if not configs:
        return
    if len(documents) != 1:
        # hydra reads one ClusterConfig per file; a second document would be
        # silently ignored by the CLI.
        raise Invalid(f"{label}: a hydra ClusterConfig must be the only document in its file")
    result = run(["hydra", "cluster", "render", "-f", str(path)], label)
    if result.returncode:
        raise Invalid(f"{label}: hydra cluster render failed\n{result.stderr}")
    print(f"{label}: hydra ClusterConfig renders")


def ci_access_validate(root, paths):
    """Check ci/hydra-mgmt-access.yaml equals `hydra ci render` of the clusters.

    `paths` is _validate's file set (git-listed, symlinks already refused), so
    this check reads exactly the hydra.yaml files the rest of validation does.
    """
    rel = {p.relative_to(root) for p in paths if p.exists()}
    clusters = sorted(p for p in rel if len(p.parts) == 3 and p.parts[0] == "clusters" and p.name == "hydra.yaml")
    has_management, has_access = Path(CI_MANAGEMENT) in rel, Path(CI_ACCESS) in rel
    has_kubeconfig = Path(CI_KUBECONFIG) in rel
    if not has_management:
        # The access file can no longer be regenerated, and the kubeconfig no
        # longer checked against the cluster it reaches: refuse, not skip.
        for present, name in ((has_access, CI_ACCESS), (has_kubeconfig, CI_KUBECONFIG)):
            if present:
                raise Invalid(f"{name}: present, but {CI_MANAGEMENT} is not; it is derived from it. "
                              f"Restore it, or remove {name} too")
        return  # no management cluster described here: nothing to render
    command = ["hydra", "ci", "render", "--management", CI_MANAGEMENT]
    for cluster in clusters:
        command += ["-f", str(cluster)]
    users = []
    if Path(CI_USERS) in rel:
        users = [line.strip() for line in (root / CI_USERS).read_text().splitlines()
                 if line.strip() and not line.lstrip().startswith("#")]
    for user in users:
        command += ["--user", user]
    if users:
        # CI's identities are exactly the listed token users (PET-106): the
        # ServiceAccount and its long-lived token are not rendered.
        command += ["--no-service-account"]
    # The workflow copies the kubeconfig on every run, so it is checked
    # whenever it is in the tree, and required whenever a user is listed.
    if users or has_kubeconfig:
        ci_kubeconfig_validate(root, rel, bool(users))
    shown = " ".join(command) + f" -o {CI_ACCESS}"
    try:
        result = subprocess.run(command, cwd=root, capture_output=True, text=True, check=False,
                                timeout=TOOL_TIMEOUT)
    except subprocess.TimeoutExpired as error:
        raise Invalid(f"{CI_ACCESS}: hydra ci render timed out after {TOOL_TIMEOUT}s") from error
    if result.returncode:
        raise Invalid(f"{CI_ACCESS}: hydra ci render failed\n{result.stderr}")
    access = root / CI_ACCESS
    if not has_access or access.read_text() != result.stdout:
        raise Invalid(f"{CI_ACCESS}: differs from a fresh render. Regenerate it with\n  {shown}\n"
                      "review the diff, and apply it to the management cluster by hand (ci/README.md)")
    print(f"{CI_ACCESS}: matches hydra ci render of {len(clusters)} clusters")


def management_identity(root):
    """The management cluster's API host:port and the audiences its token
    authenticators accept, from its own hydra.yaml."""
    docs = list(parse((root / CI_MANAGEMENT).read_text(), CI_MANAGEMENT))
    cfg = docs[0] if docs and isinstance(docs[0], dict) else {}
    meta, spec = cfg.get("metadata") or {}, cfg.get("spec") or {}
    endpoint = str((spec.get("network") or {}).get("controlPlaneEndpoint") or "")
    host, _, port = endpoint.partition(":")
    audiences = set()
    for jwt in ((spec.get("controlPlane") or {}).get("authentication") or {}).get("jwt") or []:
        if isinstance(jwt, dict):
            audiences.update(jwt.get("audiences") or [f"hydra:{meta.get('name')}"])
    return host, int(port or 6443), audiences


def ci_kubeconfig_validate(root, rel, required):
    """Check CI's committed kubeconfig reaches the management cluster and
    carries no credential.

    It is committed and reviewed, so it may hold only the management API's
    address (exactly the management cluster's controlPlaneEndpoint), its CA,
    and `hydra ci token --audience <an audience that cluster accepts>`. A
    token sent anywhere else, or a credential in the file, is refused.
    """
    if Path(CI_KUBECONFIG) not in rel:
        if required:
            raise Invalid(f"{CI_USERS} names token users but {CI_KUBECONFIG} is missing; "
                          "write it with hydra ci init --user --kubeconfig-out")
        return
    bad = lambda why: Invalid(f"{CI_KUBECONFIG}: {why}")  # noqa: E731
    docs = list(parse((root / CI_KUBECONFIG).read_text(), CI_KUBECONFIG))
    if len(docs) != 1 or not isinstance(docs[0], dict) or docs[0].get("kind") != "Config":
        raise bad("must be one kubeconfig document")
    host, port, audiences = management_identity(root)
    if not host:
        raise bad(f"{CI_MANAGEMENT} has no controlPlaneEndpoint to check the server against")
    if not audiences:
        raise bad(f"{CI_MANAGEMENT} trusts no token issuer (spec.controlPlane.authentication)")
    clusters, users = docs[0].get("clusters"), docs[0].get("users")
    for name, entries in (("clusters", clusters), ("users", users)):
        if not isinstance(entries, list) or not entries or not all(isinstance(e, dict) for e in entries):
            raise bad(f"{name} must be a non-empty list of entries")
    for entry in clusters:
        c = entry.get("cluster")
        if not isinstance(c, dict) or set(c) != {"server", "certificate-authority-data"}:
            raise bad("each cluster may hold exactly server and certificate-authority-data "
                      "(no proxy-url, insecure-skip-tls-verify or CA file)")
        if not isinstance(c["certificate-authority-data"], str) or not c["certificate-authority-data"].strip():
            raise bad("the server must be verified with an embedded CA")
        url = urllib.parse.urlsplit(str(c["server"]))
        try:
            url_port = url.port or 443
        except ValueError:
            url_port = None
        if (url.scheme != "https" or url.username or url.password or url.path not in ("", "/")
                or url.query or url.fragment or url.hostname != host or url_port != port):
            raise bad(f"the server must be https://{host}:{port}, the management cluster's "
                      f"controlPlaneEndpoint, got {c['server']!r}")
    for entry in users:
        user = entry.get("user")
        if not isinstance(user, dict) or set(user) != {"exec"}:
            raise bad(f"user {entry.get('name')!r} may hold only the exec plugin: "
                      "a committed kubeconfig carries no credential")
        ex = user["exec"]
        args = ex.get("args") if isinstance(ex, dict) else None
        if (not isinstance(ex, dict) or ex.get("command") != "hydra" or not isinstance(args, list)
                or len(args) != 4 or args[:3] != ["ci", "token", "--audience"]
                or ex.get("interactiveMode") != "Never" or ex.get("env")):
            raise bad(f"user {entry.get('name')!r} must authenticate with exactly "
                      "`hydra ci token --audience <audience>` (interactiveMode Never, no env)")
        if args[3] not in audiences:
            raise bad(f"the audience {args[3]!r} is not one the management cluster accepts {sorted(audiences)}")
    print(f"{CI_KUBECONFIG}: reaches https://{host}:{port} with hydra ci token; no credential")


def validate(root):
    with tempfile.TemporaryDirectory(prefix="gitops-schema-cache-") as cache:
        _validate(root, cache)


def _validate(root, cache):
    root = root.resolve()
    # Include new files locally, and committed files even when .gitignore matches.
    result = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                            cwd=root, capture_output=True, text=True, check=True)
    paths = sorted({root / name for name in result.stdout.split("\0") if name})
    builds = set()
    for path in paths:
        # Check before exists(): dangling links otherwise look like deleted files.
        # Directory/extensionless links can also be consumed by Argo or Kustomize.
        # Rejecting every listed symlink is the whole guard: git records a
        # symlinked directory as a link blob and never lists paths through it,
        # so a surviving path cannot resolve outside the repository.
        if path.is_symlink():
            raise Invalid(f"{path.relative_to(root)}: repository symlinks are not allowed")
        if not path.exists():  # locally deleted, not staged yet
            continue
        if path.name not in KUSTOMIZATIONS and path.suffix.lower() not in {".yaml", ".yml", ".json"}:
            continue
        label = str(path.relative_to(root))
        resources = []
        documents = list(parse(path.read_text(), label))
        for document in documents:
            inspect_document(document, root, label, resources, path.relative_to(root))
        schema_validate(resources, label, cache)
        hydra_validate(path, documents, label)
        if path.name in KUSTOMIZATIONS:
            builds.add(path.parent)
    for directory in sorted(builds):
        label = f"kustomize build {directory.relative_to(root)}"
        result = run(["kustomize", "build", str(directory)], label)
        if result.returncode:
            raise Invalid(f"{label}: failed\n{result.stderr}")
        resources = []
        for document in parse(result.stdout, label):
            inspect_document(document, root, label, resources, directory.relative_to(root))
        schema_validate(resources, label, cache)
    ci_access_validate(root, paths)
    print(f"GitOps validation passed; built {len(builds)} Kustomize directories.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", nargs="?", type=Path, default=REPO)
    args = parser.parse_args()
    try:
        validate(args.root)
    except (Invalid, OSError, subprocess.CalledProcessError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)
