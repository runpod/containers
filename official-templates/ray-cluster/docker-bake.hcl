# The ray-cluster image layers Ray onto the published runpod/pytorch-cluster
# images (which already carry RDMA + the DCGM/Prometheus/Grafana monitoring
# stack). Each entry below MUST correspond to a runpod/pytorch-cluster tag
# produced by official-templates/pytorch-cluster/docker-bake.hcl.
#
# Curated subset, like pytorch-cluster — add entries as more Ray images are
# needed. RELEASE_VERSION / RELEASE_SUFFIX come from official-templates/shared/
# versions.hcl (pass it with -f, as bake.sh does).

# The published runpod/pytorch-cluster version this Ray layer builds FROM.
# INTENTIONALLY separate from RELEASE_VERSION (the Ray image's own tag): the two
# families have their own version series, and on a PR the cluster base may not
# be published at the Ray image's version, so we build on top of a cluster image
# that actually exists. CI sets this to the in-run cluster tag when
# pytorch-cluster is part of the build, or its last released version otherwise
# (see base.yml build-ray-cluster). The default is a released pytorch-cluster
# version for local runs; bump it when a newer cluster release is published.
# 1.4.1 still picks the monitoring head by hostname, not NODE_RANK, so the
# contract test's head-check step fails on it until the next cluster release.
variable "CLUSTER_BASE_VERSION" {
  default = "1.4.1"
}

# `-dev` when the cluster image this builds FROM was built into the private
# repos in the same run; empty when it comes from the public ones.
variable "CLUSTER_BASE_REPO_SUFFIX" {
  default = ""
}

variable "RAY_VERSION" {
  # Ray >= 2.54 so token authentication covers the dashboard agent too. Keep
  # in sync with the
  # Dockerfile's RAY_VERSION default and re-resolve requirements.txt.
  default = "2.59.0"
}

variable "RAY_CLUSTER_BUILDS" {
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
  targets = concat([
    for b in RAY_CLUSTER_BUILDS :
    "ray-cluster-${b.ubuntu_name}-cu${b.cuda_code}-torch${b.torch_code}"
  ], ["ray-cluster-inference"])
}

# Per-CUDA-major groups so CI can shard the matrix across separate runners
# (mirrors pytorch-cluster).
group "cu1281" {
  targets = concat([
    for b in RAY_CLUSTER_BUILDS :
    "ray-cluster-${b.ubuntu_name}-cu${b.cuda_code}-torch${b.torch_code}"
    if b.cuda_code == "1281"
  ], inference_targets("1281"))
}

group "cu1290" {
  targets = concat([
    for b in RAY_CLUSTER_BUILDS :
    "ray-cluster-${b.ubuntu_name}-cu${b.cuda_code}-torch${b.torch_code}"
    if b.cuda_code == "1290"
  ], inference_targets("1290"))
}

group "cu1300" {
  targets = concat([
    for b in RAY_CLUSTER_BUILDS :
    "ray-cluster-${b.ubuntu_name}-cu${b.cuda_code}-torch${b.torch_code}"
    if b.cuda_code == "1300"
  ], inference_targets("1300"))
}

group "cu1320" {
  targets = concat([
    for b in RAY_CLUSTER_BUILDS :
    "ray-cluster-${b.ubuntu_name}-cu${b.cuda_code}-torch${b.torch_code}"
    if b.cuda_code == "1320"
  ], inference_targets("1320"))
}

group "cu1331" {
  targets = concat([
    for b in RAY_CLUSTER_BUILDS :
    "ray-cluster-${b.ubuntu_name}-cu${b.cuda_code}-torch${b.torch_code}"
    if b.cuda_code == "1331"
  ], inference_targets("1331"))
}

target "ray-cluster-base" {
  inherits   = ["_oci-labels"]
  context    = "official-templates/ray-cluster"
  dockerfile = "Dockerfile"
  platforms  = ["linux/amd64"]

  labels = {
    "org.opencontainers.image.title"       = "Runpod Ray Cluster"
    "org.opencontainers.image.description" = "Ray head/worker image for Runpod Instant Clusters, layered on runpod/pytorch-cluster with Ray metrics wired into its monitoring stack."
  }
}

target "ray-cluster-matrix" {
  matrix = {
    build = RAY_CLUSTER_BUILDS
  }

  name = "ray-cluster-${build.ubuntu_name}-cu${build.cuda_code}-torch${build.torch_code}"

  inherits = ["ray-cluster-base"]

  args = {
    # Build FROM the published runpod/pytorch-cluster image CI picked (see
    # CLUSTER_BASE_VERSION): the in-run cluster tag when pytorch-cluster was
    # rebuilt in this run, else the last released one.
    BASE_IMAGE   = "runpod/pytorch-cluster${CLUSTER_BASE_REPO_SUFFIX}:${CLUSTER_BASE_VERSION}-cu${build.cuda_code}-torch${build.torch_code}-${build.ubuntu_name}"
    RAY_VERSION  = "${RAY_VERSION}"
  }

  # The Ray image's OWN tag keeps RELEASE_SUFFIX so dev/PR builds don't clobber
  # the released tag. Published under runpod/ray-cluster.
  tags = [
    "runpod/ray-cluster${REPO_SUFFIX}:${RELEASE_VERSION}${RELEASE_SUFFIX}-cu${build.cuda_code}-torch${build.torch_code}-${build.ubuntu_name}",
  ]
}

# The inference variant (inference/): vLLM on one Ray build, the one whose torch
# vLLM pins (see inference/Dockerfile). Built FROM that target in the same run
# rather than a published tag, so the two always share a Ray image and version,
# and published under the same repo with an -inference tag.
variable "INFERENCE_BASE" {
  default = { cuda_code = "1300", torch_code = "2130", ubuntu_name = "ubuntu2404" }
}

# The inference target, for the CUDA group of INFERENCE_BASE only: that group
# builds the target it is FROM.
function "inference_targets" {
  params = [cuda_code]
  result = cuda_code == INFERENCE_BASE.cuda_code ? ["ray-cluster-inference"] : []
}

target "ray-cluster-inference" {
  inherits   = ["_oci-labels"]
  context    = "official-templates/ray-cluster/inference"
  dockerfile = "Dockerfile"
  platforms  = ["linux/amd64"]

  labels = {
    "org.opencontainers.image.title"       = "Runpod Ray Cluster (inference)"
    "org.opencontainers.image.description" = "Inference variant of runpod/ray-cluster: serves a model with vLLM on Ray Serve, behind LiteLLM."
  }
  contexts = {
    ray-cluster = "target:ray-cluster-${INFERENCE_BASE.ubuntu_name}-cu${INFERENCE_BASE.cuda_code}-torch${INFERENCE_BASE.torch_code}"
  }
  tags = [
    "runpod/ray-cluster${REPO_SUFFIX}:${RELEASE_VERSION}${RELEASE_SUFFIX}-inference-cu${INFERENCE_BASE.cuda_code}-torch${INFERENCE_BASE.torch_code}-${INFERENCE_BASE.ubuntu_name}",
  ]
}
