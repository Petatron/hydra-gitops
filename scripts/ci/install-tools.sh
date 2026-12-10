#!/usr/bin/env bash
# Install the same release binaries locally and in Actions; verify committed hashes.
set -euo pipefail
dest="${1:?usage: install-tools.sh ABSOLUTE_BIN_DIRECTORY}"
checksums="$(cd "$(dirname "$0")" && pwd)/tool-checksums.txt"
mkdir -p "$dest"
os=$(uname -s | tr '[:upper:]' '[:lower:]')
case "$os" in linux|darwin) ;; *) echo 'Unsupported OS' >&2; exit 1 ;; esac
case "$(uname -m)" in
  x86_64) arch=amd64 ;;
  arm64|aarch64) arch=arm64 ;;
  *) echo 'Unsupported architecture' >&2; exit 1 ;;
esac
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"
download() {
  local base="$1" archive="$2" binary="$3"
  curl --fail --silent --show-error --location --retry 3 "$base/$archive" -o "$archive"
  awk -v file="$archive" '$2 == file {print}' "$checksums" > selected-checksum
  test -s selected-checksum
  shasum -a 256 -c selected-checksum
  tar -xzf "$archive" "$binary"
  install -m 0755 "$binary" "$dest/$binary"
}
download 'https://github.com/yannh/kubeconform/releases/download/v0.8.0' \
  "kubeconform-$os-$arch.tar.gz" kubeconform
download 'https://github.com/kubernetes-sigs/kustomize/releases/download/kustomize%2Fv5.8.1' \
  "kustomize_v5.8.1_${os}_${arch}.tar.gz" kustomize
download 'https://github.com/rhysd/actionlint/releases/download/v1.7.12' \
  "actionlint_1.7.12_${os}_${arch}.tar.gz" actionlint
# hydra ships bare binaries, not archives. It checks each cluster's hydra.yaml
# (validate.py renders it) and the hydra deploy workflow plans and applies with
# it. v0.6.0 began installing Cilium through Cluster API Add-on Provider Helm
# (cni: hydra, ciliumVersion, PET-100); v0.7.0 also waits for Cilium's agents
# and operator to roll out, read through the workload cluster's API (PET-103);
# v0.8.0 restarts them when Cilium's values change (rollOutCiliumPods, PET-105);
# v0.9.0 adds `hydra ci render`, which validate.py runs to check that
# ci/hydra-mgmt-access.yaml equals a fresh render (PET-104); v0.10.0 adds
# spec.controlPlane.authentication and `hydra ci token` (PET-106); v0.11.0
# adds keda to the addon catalogue (PET-95); v0.12.0 declares any Helm chart
# in full in spec.addons, protected by the hydra.io/protected label (PET-109);
# v0.13.0 runs each cluster's Cluster Autoscaler on the management cluster
# (spec.autoscaler: hydra) and adds scaleDown: false pools (PET-110);
# v0.13.2 renders the same objects as v0.13.0: it adds the Homebrew tap
# (v0.13.1, PET-111) and restates the control-plane MHC timeout comment
# against measured boot times (PET-77); v0.14.0 closes the hydra-ci-guard
# gaps (PET-107): CI writes only clusters rendered here, by label, exact
# name, version, owners and references, keeps each endpoint, and leaves
# Namespaces as they are.
# The hydra-* lines in tool-checksums.txt are v0.14.0's.
download_binary() {
  local base="$1" asset="$2" binary="$3"
  curl --fail --silent --show-error --location --retry 3 "$base/$asset" -o "$asset"
  awk -v file="$asset" '$2 == file {print}' "$checksums" > selected-checksum
  test -s selected-checksum
  shasum -a 256 -c selected-checksum
  install -m 0755 "$asset" "$dest/$binary"
}
download_binary 'https://github.com/Petatron/hydra/releases/download/v0.14.0' \
  "hydra-$os-$arch" hydra
