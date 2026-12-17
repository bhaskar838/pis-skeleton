#!/usr/bin/env bash
# Installs a one-node k3s for the sandbox's Kubernetes backend (ADR-0114) with gVisor's runsc as a containerd runtime,
# applies infra/k8s/sandbox.yaml (the RuntimeClass gvisor, the namespaces, the launcher's account and the default
# deny) and writes a kubeconfig for the user who runs the tests: the build server runs
# services/sandbox_launcher/tests/test_sandbox_k8s.py against it. Needs gVisor first (scripts/install_gvisor.sh);
# Ubuntu or Debian, x86_64 or arm64; sudo. Idempotent. Run from the repository's root.
#
#   scripts/install_k3s.sh                                    the release this repository was tested with
#   INSTALL_K3S_VERSION=v1.37.3+k3s1 scripts/install_k3s.sh   another one
#
# k3s's own containerd, not Docker's: the cluster pulls tools from the registry itself (a loopback registry over
# HTTP, as the tests run one). Nothing that k3s does not need: no ingress, load balancer, metrics or storage class.
# Every pod gets at most 256 processes (the kubelet's pod-max-pids): Kubernetes sets no cap per container.
set -euo pipefail
command -v runsc >/dev/null || { echo "gVisor is not installed: run scripts/install_gvisor.sh first" >&2; exit 1; }
version=${INSTALL_K3S_VERSION:-v1.37.3+k3s1}

# k3s finds crun, nvidia and the WebAssembly shims by itself, never runsc: its containerd config (version 3, k3s's
# own "base" template) gets the runtime from this template, which k3s reads at every start.
template=/var/lib/rancher/k3s/agent/etc/containerd/config-v3.toml.tmpl
sudo mkdir -p "$(dirname "$template")"
sudo tee "$template" >/dev/null <<'EOF'
{{ template "base" . }}

[plugins."io.containerd.cri.v1.runtime".containerd.runtimes.runsc]
  runtime_type = "io.containerd.runsc.v1"
EOF

if ! k3s --version 2>/dev/null | grep -q "${version}"; then
  installer=$(mktemp)
  curl -fsSL https://get.k3s.io -o "$installer"  # it checks the binary against the release's sha256 sums
  sudo env INSTALL_K3S_VERSION="$version" INSTALL_K3S_EXEC="server --disable traefik --disable servicelb \
--disable metrics-server --disable local-storage --kubelet-arg=pod-max-pids=256 --write-kubeconfig-mode=600" \
    sh "$installer"
  rm -f "$installer"
else
  sudo systemctl restart k3s  # the template is read at start
fi

for _ in $(seq 1 60); do
  sudo k3s kubectl get nodes 2>/dev/null | grep -q " Ready " && break
  sleep 2
done
sudo grep -q 'runtimes.runsc]' /var/lib/rancher/k3s/agent/etc/containerd/config.toml ||
  { echo "k3s's containerd has no runsc runtime" >&2; exit 1; }
sudo k3s kubectl apply -f infra/k8s/sandbox.yaml

mkdir -p "$HOME/.kube"
sudo install -o "$(id -u)" -g "$(id -g)" -m 600 /etc/rancher/k3s/k3s.yaml "$HOME/.kube/k3s.yaml"
k3s --version | head -1
echo "DCS_TEST_KUBECONFIG=$HOME/.kube/k3s.yaml"
