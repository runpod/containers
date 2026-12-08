# Curated sandbox images. CPU only — sandboxes run under gVisor without GPUs
# for the MVP, so there is no CUDA matrix here.

group "default" {
  targets = ["sandbox-ubuntu"]
}

target "sandbox-ubuntu" {
  inherits   = ["_oci-labels"]
  context    = "official-templates/sandbox-ubuntu"
  dockerfile = "Dockerfile"
  platforms  = ["linux/amd64"]

  labels = {
    "org.opencontainers.image.title"       = "Runpod Sandbox Ubuntu"
    "org.opencontainers.image.description" = "Runpod sandbox base image: a minimal Ubuntu rootfs that runs under gVisor for the sandbox runtime."
  }

  args = {
    # Digest-pinned: the warm pool is keyed on the image, and `ubuntu:26.04`
    # is rebuilt upstream every few weeks.
    BASE_IMAGE = "ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd"
  }

  tags = [
    "runpod/ubuntu${REPO_SUFFIX}:${RELEASE_VERSION}${RELEASE_SUFFIX}-sandbox-ubuntu2604",
  ]
}
