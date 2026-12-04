# k3s agent image for Runpod K8S cluster pods. amd64 and arm64 (GB10/Grace hosts), in one
# multi-platform image.

variable "K3S_VERSION" {
  default = "v1.37.2+k3s1"
}

# Remove with the runc swap in k3s-node.sh once k3s bundles runc >= 1.4.4.
variable "RUNC_VERSION" {
  default = "v1.4.4"
}

# The apt package version of nvidia-container-toolkit and its libraries.
variable "NVIDIA_CTK_VERSION" {
  default = "1.20.1-1"
}

group "default" {
  targets = ["k3s-node"]
}

target "k3s-node" {
  inherits   = ["_oci-labels"]
  context    = "official-templates/k3s-node"
  dockerfile = "Dockerfile"
  platforms  = ["linux/amd64", "linux/arm64"]

  labels = {
    "org.opencontainers.image.title"       = "Runpod K8S cluster node"
    "org.opencontainers.image.description" = "k3s agent image for Runpod K8S cluster pods: containerd, flannel, the NVIDIA Container Toolkit and WireGuard tools."
  }

  args = {
    # Digest-pinned, so a rebuild without a change here yields the same OS layer.
    BASE_IMAGE = "ubuntu:24.04@sha256:24737cef17f4e22b1977df7d9a05e77c4e28b7da5b8911f8d8ccda136bf3573c"

    K3S_VERSION      = K3S_VERSION
    K3S_SHA256_AMD64 = "265b3ee6a3198ef14033c63ef46cbb32370d83795199fb6d1b01f21575eddbda"
    K3S_SHA256_ARM64 = "a779ccf1e5e2e33a62f5a29c2f1c0bbf99431e100579d4c10f0aa0742a6aa84b"

    RUNC_VERSION      = RUNC_VERSION
    RUNC_SHA256_AMD64 = "378e4c545dee19f310bf470fae5b4d1362d740f3f10a5eb6f788ca392c4592de"
    RUNC_SHA256_ARM64 = "c8a884f3d884664feef2ad227d980f28963798b61c9351a1882b7a675393403f"

    NVIDIA_CTK_VERSION = NVIDIA_CTK_VERSION
  }

  # The k3s version without its build suffix: v1.37.2+k3s1 -> k3s-v1.37.2.
  tags = [
    "runpod/k3s-node${REPO_SUFFIX}:${RELEASE_VERSION}${RELEASE_SUFFIX}-k3s-${split("+", K3S_VERSION)[0]}",
  ]
}
