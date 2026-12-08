# Autoresearch template
# Builds on runpod/base: one image per CUDA/Ubuntu combo the CUDA base offers
# (shared/versions.hcl).

# Which published runpod/base to build FROM — in-run base tag when base was
# rebuilt in this run, else the last released base (see base.yml).
variable "BASE_VERSION" {
  default = "2.0.0"
}

# Repo suffix of that runpod/base: "-dev" when CI built it in this run on the
# dev env (runpod/base-dev), else empty — a published base is public.
variable "BASE_REPO_SUFFIX" {
  default = ""
}

variable "AUTORESEARCH_BUILDS" {
  default = flatten([
    for cuda in CUDA_VERSIONS : [
      for ubuntu in UBUNTU_VERSIONS : {
        ubuntu_name = ubuntu.name
        cuda_code   = replace(cuda.version, ".", "")
      } if contains(cuda.ubuntu, ubuntu.version)
    ]
  ])
}

group "default" {
  targets = [
    for build in AUTORESEARCH_BUILDS :
    "autoresearch-${build.ubuntu_name}-cuda${build.cuda_code}"
  ]
}

group "cuda1281" {
  targets = [
    for build in AUTORESEARCH_BUILDS :
    "autoresearch-${build.ubuntu_name}-cuda${build.cuda_code}"
    if build.cuda_code == "1281"
  ]
}

group "cuda1290" {
  targets = [
    for build in AUTORESEARCH_BUILDS :
    "autoresearch-${build.ubuntu_name}-cuda${build.cuda_code}"
    if build.cuda_code == "1290"
  ]
}

group "cuda1300" {
  targets = [
    for build in AUTORESEARCH_BUILDS :
    "autoresearch-${build.ubuntu_name}-cuda${build.cuda_code}"
    if build.cuda_code == "1300"
  ]
}

group "cuda1320" {
  targets = [
    for build in AUTORESEARCH_BUILDS :
    "autoresearch-${build.ubuntu_name}-cuda${build.cuda_code}"
    if build.cuda_code == "1320"
  ]
}

group "cuda1331" {
  targets = [
    for build in AUTORESEARCH_BUILDS :
    "autoresearch-${build.ubuntu_name}-cuda${build.cuda_code}"
    if build.cuda_code == "1331"
  ]
}

target "autoresearch-base" {
  inherits   = ["_oci-labels"]
  context    = "official-templates/autoresearch"
  dockerfile = "Dockerfile"
  platforms  = ["linux/amd64"]
  labels = {
    "org.opencontainers.image.title"       = "Runpod Autoresearch"
    "org.opencontainers.image.description" = "Runpod image for autoresearch, Karpathy's autonomous ML research loop, built on runpod/base."
  }
}

target "autoresearch-matrix" {
  inherits = ["autoresearch-base"]

  matrix = {
    build = AUTORESEARCH_BUILDS
  }

  name = "autoresearch-${build.ubuntu_name}-cuda${build.cuda_code}"

  args = {
    BASE_IMAGE = "runpod/base${BASE_REPO_SUFFIX}:${BASE_VERSION}-cuda${build.cuda_code}-${build.ubuntu_name}"
  }

  tags = [
    "runpod/autoresearch${REPO_SUFFIX}:${RELEASE_VERSION}${RELEASE_SUFFIX}-cuda${build.cuda_code}-${build.ubuntu_name}",
  ]
}
