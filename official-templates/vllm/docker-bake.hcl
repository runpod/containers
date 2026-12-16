# Bump VLLM_VERSION and VLLM_DIGEST together; the digest is the index digest
# from `docker buildx imagetools inspect vllm/vllm-openai:<version>`.

variable "VLLM_VERSION" {
  default = "v0.35.0"
}

variable "VLLM_DIGEST" {
  default = "sha256:626d4b152473e627bf5e90e91e4e37a654e9e3701c27926e89acec55a6cc3c56"
}

group "default" {
  targets = ["vllm"]
}

target "vllm" {
  inherits   = ["_oci-labels"]
  context    = "official-templates/vllm"
  dockerfile = "Dockerfile"
  platforms  = ["linux/amd64"]

  labels = {
    "org.opencontainers.image.title"       = "Runpod vLLM"
    "org.opencontainers.image.description" = "OpenAI-compatible LLM server on the pinned vllm/vllm-openai image, with an API key required on every route."
  }

  args = {
    VLLM_IMAGE = "vllm/vllm-openai:${VLLM_VERSION}@${VLLM_DIGEST}"
  }

  tags = [
    "runpod/vllm-openai${REPO_SUFFIX}:${RELEASE_VERSION}${RELEASE_SUFFIX}-vllm${VLLM_VERSION}"
  ]
}
