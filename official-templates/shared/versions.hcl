variable "RELEASE_VERSION" {
  # Fallback for local `docker buildx bake` runs. In CI this is overridden
  # from the latest git tag + Conventional Commits (see compute-version action).
  default = "1.0.7"
}

variable "RELEASE_SUFFIX" {
  default = "" # Set by CI, not used by humans.
}

# Appended to every image repo we publish to: "-dev" sends the dev env
# to the private runpod/<repo>-dev repos, empty keeps the public ones. Set by
# CI from the compute-version action's repo-suffix output.
variable "REPO_SUFFIX" {
  default = ""
}

# CUDA bases only. nvidia/cuda publishes ubuntu26.04 images from CUDA 13.3
# on; 13.3.1 is built on 24.04 only for now. To add 26.04, list it here and
# in the ubuntu list of a CUDA version that ships it (13.3 or newer). The CPU
# base targets 26.04 already exist (base/docker-bake.hcl).
UBUNTU_VERSIONS = [
  {
    version = "24.04"
    name = "ubuntu2404"
  }
]

CUDA_VERSIONS = [
  {
    version = "12.8.1"
    ubuntu = ["24.04"]
  },
  {
    version = "12.9.0"
    ubuntu = ["24.04"]
  },
  {
    version = "13.0.0"
    ubuntu = ["24.04"]
  },
  {
    version = "13.2.0"
    ubuntu = ["24.04"]
  },
  {
    version = "13.3.1"
    ubuntu = ["24.04"]
  }
]
