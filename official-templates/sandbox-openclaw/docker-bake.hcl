# OpenClaw sandbox image, layered on the upstream release.
#
# Upstream also publishes `-browser` variants with Chromium baked in. We do
# not build them: a baked browser cannot be kept patched (theirs currently
# trails the fixed release by two major versions, with actively exploited
# CVEs), and its only benefit is skipping a one-off install at first use.

variable "OPENCLAW_VERSION" {
  default = "2026.12.16"
}

variable "OPENCLAW_DIGEST" {
  # Pinned alongside the version so the tag we publish and the bits we build
  # on can never drift apart.
  default = "sha256:66683153cbaeca24ef0ffcacffd189b4a106747830ef6ee3bf5a7d7a53588dfa"
}

group "default" {
  targets = ["sandbox-openclaw"]
}

target "sandbox-openclaw" {
  inherits   = ["_oci-labels"]
  context    = "official-templates/sandbox-openclaw"
  dockerfile = "Dockerfile"

  # The sshd wrapper and config are shared with sandbox-ubuntu.
  contexts = {
    sandbox-ubuntu = "official-templates/sandbox-ubuntu"
  }
  platforms  = ["linux/amd64"]

  labels = {
    "org.opencontainers.image.title"       = "Runpod Sandbox OpenClaw"
    "org.opencontainers.image.description" = "Runpod sandbox image built on the upstream OpenClaw container."
  }

  args = {
    BASE_IMAGE = "ghcr.io/openclaw/openclaw:${OPENCLAW_VERSION}@${OPENCLAW_DIGEST}"
  }

  tags = [
    "runpod/openclaw${REPO_SUFFIX}:${RELEASE_VERSION}${RELEASE_SUFFIX}-sandbox-${OPENCLAW_VERSION}",
  ]
}
