# Blender template
# Builds on the CPU runpod/base (Ubuntu 24.04): Blender ships its own CUDA and
# OptiX kernels and needs only the host's NVIDIA driver, which the container
# runtime mounts, so no CUDA toolkit and no CUDA matrix. Each Blender release
# in BLENDER_VERSIONS is one image, tagged with its version, so releases can
# ship side by side.

# Which published runpod/base to build FROM — in-run base tag when base was
# rebuilt in this run, else the last released base (see base.yml).
variable "BASE_VERSION" {
  default = "3.1.0"
}

# Repo suffix of that runpod/base: "-dev" when CI built it in this run on the
# dev env (runpod/base-dev), else empty — a published base is public.
variable "BASE_REPO_SUFFIX" {
  default = ""
}

# One entry per Blender release. sha256 is the linux-x64 tarball's, from
# https://download.blender.org/release/Blender<major.minor>/blender-<version>.sha256
variable "BLENDER_VERSIONS" {
  default = [
    { version = "5.3.1", sha256 = "32949925325bb85ee4273ea4c05841aa7abad81c5549c1543409f6824bc182fe" }
  ]
}

variable "BLENDER_BUILDS" {
  default = [
    for blender in BLENDER_VERSIONS : {
      blender_version = blender.version
      blender_sha256  = blender.sha256
      # 5.3.1 -> 531, for target names
      blender_code = replace(blender.version, ".", "")
    }
  ]
}

group "default" {
  targets = [for build in BLENDER_BUILDS : "blender${build.blender_code}"]
}

target "blender-base" {
  inherits   = ["_oci-labels"]
  context    = "official-templates/blender"
  dockerfile = "Dockerfile"
  platforms  = ["linux/amd64"]

  labels = {
    "org.opencontainers.image.title"       = "Runpod Blender"
    "org.opencontainers.image.description" = "Runpod image for headless Blender: GPU rendering with Cycles (OptiX) and EEVEE, an authenticated MCP endpoint for AI clients, and a Serverless render handler."
  }
}

target "blender-matrix" {
  inherits = ["blender-base"]

  matrix = {
    build = BLENDER_BUILDS
  }

  name = "blender${build.blender_code}"

  args = {
    BASE_IMAGE      = "runpod/base${BASE_REPO_SUFFIX}:${BASE_VERSION}-ubuntu2404"
    BLENDER_VERSION = build.blender_version
    BLENDER_SHA256  = build.blender_sha256
  }

  tags = [
    "runpod/blender${REPO_SUFFIX}:${RELEASE_VERSION}${RELEASE_SUFFIX}-blender${build.blender_version}-ubuntu2404",
  ]
}
