# k3s agent image for Runpod K8S cluster pods. amd64 and arm64 (GB10/Grace hosts), in one
# multi-platform image.

variable "K3S_VERSION" {
  default = "v1.37.3+k3s1"
}

# k3s v1.37.3+k3s1 bundles runc 1.5.3, whose golang.org/x/net 0.55.0 still carries
# unfixed advisories; k3s-node.sh swaps this runc in instead. Remove with that swap
# once k3s bundles runc >= v1.6.0.
variable "RUNC_VERSION" {
  default = "v1.6.0"
}

# The apt package version of nvidia-container-toolkit and its libraries.
variable "NVIDIA_CTK_VERSION" {
  default = "1.20.2-1"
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
    K3S_SHA256_AMD64 = "08ff1663d3e1aa392785c3d8928a33b296ccb6753037e00b490ce35a9810ec3c"
    K3S_SHA256_ARM64 = "7bbdc4f00188922273a26ab6309a9faa5ae197bd9665a2c30f9449a51693af84"

    RUNC_VERSION      = RUNC_VERSION
    RUNC_SHA256_AMD64 = "84da88622bbfa6dcccf52262ef52e81847ff5831190be71fdc7db1358bd199a4"
    RUNC_SHA256_ARM64 = "604f08e0fabd63a58853210cee48f1edd16aa79bbef15a1a7d8f07f9f4fe2f72"

    NVIDIA_CTK_VERSION = NVIDIA_CTK_VERSION
  }

  # The k3s version without its build suffix: v1.37.2+k3s1 -> k3s-v1.37.2.
  tags = [
    "runpod/k3s-node${REPO_SUFFIX}:${RELEASE_VERSION}${RELEASE_SUFFIX}-k3s-${split("+", K3S_VERSION)[0]}",
  ]
}
