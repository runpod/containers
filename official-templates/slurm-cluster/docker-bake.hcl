# runpod/slurm-cluster layers image-owned Slurm launch and static config onto
# the published runpod/pytorch-cluster images. Each entry corresponds to a
# target in official-templates/pytorch-cluster/docker-bake.hcl.

variable "CLUSTER_BASE_VERSION" {
  # Last released cluster base for local builds. CI selects the in-run base
  # when pytorch-cluster is rebuilt, or its current released version otherwise.
  default = "1.4.1"
}

variable "CLUSTER_BASE_REPO_SUFFIX" {
  default = ""
}

variable "SLURM_CLUSTER_BUILDS" {
  default = [
    { cuda_code = "1281", torch_code = "280", ubuntu_name = "ubuntu2404" },
    { cuda_code = "1281", torch_code = "2130", ubuntu_name = "ubuntu2404" },
    { cuda_code = "1290", torch_code = "280", ubuntu_name = "ubuntu2404" },
    { cuda_code = "1290", torch_code = "2130", ubuntu_name = "ubuntu2404" },
    { cuda_code = "1300", torch_code = "2130", ubuntu_name = "ubuntu2404" },
    { cuda_code = "1300", torch_code = "2150", ubuntu_name = "ubuntu2404" },
    { cuda_code = "1320", torch_code = "2130", ubuntu_name = "ubuntu2404" },
    { cuda_code = "1320", torch_code = "2150", ubuntu_name = "ubuntu2404" },
    { cuda_code = "1331", torch_code = "2130", ubuntu_name = "ubuntu2404" },
    { cuda_code = "1331", torch_code = "2150", ubuntu_name = "ubuntu2404" },
  ]
}

group "default" {
  targets = [for b in SLURM_CLUSTER_BUILDS : "slurm-cluster-${b.ubuntu_name}-cu${b.cuda_code}-torch${b.torch_code}"]
}

group "cu1281" {
  targets = [for b in SLURM_CLUSTER_BUILDS : "slurm-cluster-${b.ubuntu_name}-cu${b.cuda_code}-torch${b.torch_code}" if b.cuda_code == "1281"]
}

group "cu1290" {
  targets = [for b in SLURM_CLUSTER_BUILDS : "slurm-cluster-${b.ubuntu_name}-cu${b.cuda_code}-torch${b.torch_code}" if b.cuda_code == "1290"]
}

group "cu1300" {
  targets = [for b in SLURM_CLUSTER_BUILDS : "slurm-cluster-${b.ubuntu_name}-cu${b.cuda_code}-torch${b.torch_code}" if b.cuda_code == "1300"]
}

group "cu1320" {
  targets = [for b in SLURM_CLUSTER_BUILDS : "slurm-cluster-${b.ubuntu_name}-cu${b.cuda_code}-torch${b.torch_code}" if b.cuda_code == "1320"]
}

group "cu1331" {
  targets = [for b in SLURM_CLUSTER_BUILDS : "slurm-cluster-${b.ubuntu_name}-cu${b.cuda_code}-torch${b.torch_code}" if b.cuda_code == "1331"]
}

target "slurm-cluster-base" {
  inherits   = ["_oci-labels"]
  context    = "official-templates/slurm-cluster"
  dockerfile = "Dockerfile"
  platforms  = ["linux/amd64"]
  labels = {
    "org.opencontainers.image.title"       = "Runpod Slurm Cluster"
    "org.opencontainers.image.description" = "Supported Slurm controller/compute image for Runpod Instant Clusters, with image-owned launch and static configuration."
  }
}

target "slurm-cluster-matrix" {
  matrix = {
    build = SLURM_CLUSTER_BUILDS
  }
  name      = "slurm-cluster-${build.ubuntu_name}-cu${build.cuda_code}-torch${build.torch_code}"
  inherits  = ["slurm-cluster-base"]
  args = {
    BASE_IMAGE = "runpod/pytorch-cluster${CLUSTER_BASE_REPO_SUFFIX}:${CLUSTER_BASE_VERSION}-cu${build.cuda_code}-torch${build.torch_code}-${build.ubuntu_name}"
  }
  tags = [
    "runpod/slurm-cluster${REPO_SUFFIX}:${RELEASE_VERSION}${RELEASE_SUFFIX}-cu${build.cuda_code}-torch${build.torch_code}-${build.ubuntu_name}",
  ]
}
