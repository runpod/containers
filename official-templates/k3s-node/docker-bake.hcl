# k3s agent image for Runpod K8S cluster pods. amd64 and arm64 (GB10/Grace hosts), in one
# multi-platform image.

variable "K3S_VERSION" {
  default = "v1.37.4+k3s1"
}

# The apt package version of nvidia-container-toolkit and its libraries.
variable "NVIDIA_CTK_VERSION" {
  default = "1.20.3-1"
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
    K3S_SHA256_AMD64 = "ad6b0a993104a25431e33689048daa021c446e0dbe084da22ab3efe4cea65107"
    K3S_SHA256_ARM64 = "01b36617b995c4f796072a711c52eb82631cb7340e0de07884b80ff6125118f0"


    NVIDIA_CTK_VERSION = NVIDIA_CTK_VERSION
  }

  # The k3s version without its build suffix: v1.37.3+k3s1 -> k3s-v1.37.3.
  tags = [
    "runpod/k3s-node${REPO_SUFFIX}:${RELEASE_VERSION}${RELEASE_SUFFIX}-k3s-${split("+", K3S_VERSION)[0]}",
  ]
}
