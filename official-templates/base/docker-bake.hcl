group "cpu" {
  targets = ["cpu-ubuntu2404", "cpu-ubuntu2604"]
}

group "default" {
  targets = ["cpu", "cuda-matrix"]
}

target "common-base" {
  inherits = ["_oci-labels"]
  context = "official-templates/base"
  dockerfile = "Dockerfile"
  platforms = ["linux/amd64"]
  contexts = {
    scripts = "container-template"
    proxy   = "container-template/proxy"
    logo    = "container-template"
    requirements = "official-templates/base"
    scrub_stale_metadata = "scripts"
  }
  labels = {
    "org.opencontainers.image.title"       = "Runpod Base"
    "org.opencontainers.image.description" = "Base image for Runpod official templates: CUDA/Ubuntu runtime with SSH, Jupyter, and the Runpod container tooling."
  }
}

target "cpu-ubuntu2404" {
  inherits = ["common-base"]
  tags = [
    "runpod/base${REPO_SUFFIX}:${RELEASE_VERSION}${RELEASE_SUFFIX}-ubuntu2404",
  ]
  args = {
    BASE_IMAGE = "ubuntu:24.04"
    UBUNTU_VERSION = "24.04"
  }
}

target "cpu-ubuntu2604" {
  inherits = ["common-base"]
  tags = [
    "runpod/base${REPO_SUFFIX}:${RELEASE_VERSION}${RELEASE_SUFFIX}-ubuntu2604",
  ]
  args = {
    BASE_IMAGE = "ubuntu:26.04"
    UBUNTU_VERSION = "26.04"
  }
}

target "cuda-matrix" {
  inherits = ["common-base"]
  
  name = "cuda-${combo.ubuntu_name}-${replace(combo.cuda_version, ".", "")}"
  
  matrix = {
    combo = flatten([
      for cuda in CUDA_VERSIONS: [
        for ubuntu in UBUNTU_VERSIONS: {
          ubuntu_version = ubuntu.version
          ubuntu_name = ubuntu.name
          cuda_code = replace(cuda.version, ".", "")
          cuda_version = cuda.version
        } if contains(cuda.ubuntu, ubuntu.version)
      ]
    ])
  }
  
  tags = [
    "runpod/base${REPO_SUFFIX}:${RELEASE_VERSION}${RELEASE_SUFFIX}-cuda${combo.cuda_code}-${combo.ubuntu_name}",
  ]
  
  args = {
    BASE_IMAGE = "nvidia/cuda:${combo.cuda_version}-cudnn-devel-ubuntu${combo.ubuntu_version}"
    UBUNTU_VERSION = combo.ubuntu_version
  }
}
