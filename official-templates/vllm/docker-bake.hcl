# Bump VLLM_VERSION and VLLM_DIGEST together; the digest is the index digest
# from `docker buildx imagetools inspect vllm/vllm-openai:<version>`.

variable "VLLM_VERSION" {
  default = "v0.36.0"
}

variable "VLLM_DIGEST" {
  default = "sha256:690e6f539ad5745f0637f6eb0aff180733778e80c3a15fbed66952b131456aa2"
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
