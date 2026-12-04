variable "APT_REFRESH" {
  default = ""
}

variable "ROCM_TORCH_COMBINATIONS" {
  default = [
    { rocm = "6.4.4", ubuntu = "24.04", python = "3.12", torch = "2.6.0" },
    { rocm = "6.4.4", ubuntu = "24.04", python = "3.12", torch = "2.7.1" },
  ]
}

group "rocm644" {
  targets = [
    for build in ROCM_TORCH_COMBINATIONS:
      "rocm${replace(build.rocm, ".", "")}-ubuntu${replace(build.ubuntu, ".", "")}-py${replace(build.python, ".", "")}-pytorch${replace(build.torch, ".", "")}"
      if build.rocm == "6.4.4"
  ]
}

target "rocm-base" {
  inherits = ["_oci-labels"]
  context = "official-templates/base"
  dockerfile = "Dockerfile"
  platforms = ["linux/amd64"]
  contexts = {
    scripts = "container-template"
    proxy   = "container-template/proxy"
    logo    = "container-template"
    requirements = "official-templates/rocm"
    scrub_stale_metadata = "scripts"
  }
  args = {
    RP_SKIP_PYTHON = "1"
    APT_REFRESH = APT_REFRESH
  }
  labels = {
    "org.opencontainers.image.title"       = "Runpod ROCm PyTorch"
    "org.opencontainers.image.description" = "Runpod image built on AMD's ROCm PyTorch container with the Runpod base tooling layered on top."
  }
}

target "rocm-matrix" {
  matrix = {
    build = ROCM_TORCH_COMBINATIONS
  }
  
  name = "rocm${replace(build.rocm, ".", "")}-ubuntu${replace(build.ubuntu, ".", "")}-py${replace(build.python, ".", "")}-pytorch${replace(build.torch, ".", "")}"
  
  inherits = ["rocm-base"]

  args = {
    BASE_IMAGE = "rocm/pytorch:rocm${build.rocm}_ubuntu${build.ubuntu}_py${build.python}_pytorch_release_${build.torch}"
    UBUNTU_VERSION = build.ubuntu
  }

  tags = [
    "runpod/rocm${REPO_SUFFIX}:${RELEASE_VERSION}${RELEASE_SUFFIX}-rocm${replace(build.rocm, ".", "")}-ubuntu${replace(build.ubuntu, ".", "")}-py${replace(build.python, ".", "")}-pytorch${replace(build.torch, ".", "")}",
  ]
}
