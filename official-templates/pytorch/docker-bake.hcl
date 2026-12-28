# https://pytorch.org/get-started/locally/

# Which published runpod/base to build FROM. Set by CI to the in-run base tag
# when base was rebuilt, else the last released base (see base.yml). May carry
# a suffix (e.g. 1.1.0-rc.5). Defaults to RELEASE_VERSION's default for local runs.
variable "BASE_VERSION" {
  default = "1.0.7"
}

# Repo suffix of that runpod/base: "-dev" when CI built it in this run on the
# dev env (runpod/base-dev), else empty — a published base is public.
variable "BASE_REPO_SUFFIX" {
  default = ""
}

variable "TORCH_META" {
  default = {
    "2.6.0" = {
      torchvision = "0.21.0"
    }
    "2.7.1" = {
      torchvision = "0.22.1"
    }
    "2.8.0" = {
      torchvision = "0.23.0"
    }
    # torchcodec backs torchaudio.load/save from 2.9 on; 0.9.x is the build for
    # torch 2.9. It replaces torchaudio.io, removed in 2.9, as the NVDEC path.
    "2.9.0" = {
      torchvision = "0.24.0"
      torchcodec  = "0.9.1"
    }
    "2.9.1" = {
      torchvision = "0.24.1"
      torchcodec  = "0.9.1"
    }
    # torchaudio's last release is 2.11.0 — it was dropped from the PyTorch
    # release process starting with 2.12 (decode/encode moved to TorchCodec).
    # Upstream states 2.11.0 is compatible with future torch versions, and its
    # wheel declares no dependencies, so it will not downgrade torch.
    # torchaudio.load/save are torchcodec wrappers from 2.9 on and raise
    # ImportError without it. torchcodec 0.13+ declares torch >= 2.11, so one
    # pin covers all three.
    "2.12.0" = {
      torchvision = "0.27.0"
      torchaudio  = "2.11.0"
      torchcodec  = "0.16.0"
    }
    "2.12.1" = {
      torchvision = "0.27.1"
      torchaudio  = "2.11.0"
      torchcodec  = "0.16.0"
    }
    "2.13.0" = {
      torchvision = "0.28.0"
      torchaudio  = "2.11.0"
      torchcodec  = "0.16.0"
    }
    # 2.15 is cu132/cu134 only (cu126 and cu130 were dropped). torchvision
    # 0.29.2 is the build released with it (py3-none, torch >= 2.14), and
    # torchaudio 2.11.1 is the first torchaudio with a cu132 wheel, so the
    # audio_index=cpu workaround is not needed here. torchcodec 0.17 declares
    # torch >= 2.11 in its compatibility table.
    #
    # nixl: torch 2.15 adds torch.distributed._transport, a one-sided transport
    # API whose NIXL backend (new_transport("nixl"), registered through the
    # torch.distributed.transports entry point) imports the optional `nixl`
    # package. torch does not depend on it, so it is installed here. Only the
    # nixl version is pinned in this map; the Dockerfile installs the `nixl`
    # dispatcher plus the nixl-cuXX backend wheel matching the torch index.
    "2.15.0" = {
      torchvision = "0.29.2"
      torchaudio  = "2.11.1"
      torchcodec  = "0.17.0"
      nixl        = "1.5.2"
    }
    # 2.16 keeps 2.15's cu132/cu13x-only matrix (cu126/cu128/cu129/cu130 stay
    # dropped; upstream's default is still cu132, with cu135 added as the new
    # top index — we build cu132). torchvision 0.29.2 (py3-none, torch >= 2.14)
    # and torchaudio 2.11.1 (the first torchaudio with a cu132 wheel) are the
    # same builds as 2.15 and carry no torch upper bound. torchcodec 1.0.0 is
    # compatible with torch >= 2.11 (py3-none) and ships the cu132 wheel.
    # nixl 1.6.0 is the current backend for torch.distributed._transport (2.15+).
    "2.16.0" = {
      torchvision = "0.29.2"
      torchaudio  = "2.11.1"
      torchcodec  = "1.0.0"
      nixl        = "1.6.0"
    }
  }
}

# We need to grab the most compatible wheel for a given CUDA version and Torch version pair
# At times, this requires grabbing a wheel built for a different CUDA version.
# Torch 2.12+ ships no cu128 wheels: CUDA 12.8 was deprecated in 2.12 and
# removed from the build matrix in 2.13. cu129 is the substitute for the
# 12.x bases — it stays in the 2.12/2.13 release matrices (see CUDA_ARCHES
# in .github/scripts/generate_binary_build_matrix.py on release/2.12 and
# release/2.13) and carries the same SM list as cu130 on x86_64. The other
# 12.x option, cu126, stops at sm_90 and ships no PTX, so it cannot run on
# Blackwell at all — avoid it for these versions.
#
# 2.12.0 is CUDA 13 only: cu129 landed in the 2.12 matrix after .0, so
# 2.12.0+cu129 wheels do not exist. 2.12.1 covers the 12.x bases instead.
variable "CUDA_TORCH_COMBINATIONS" {
  default = [
    { cuda_version = "12.8.1", torch = "2.6.0", whl_src = "126" },
    { cuda_version = "12.8.1", torch = "2.7.1", whl_src = "128" },
    { cuda_version = "12.8.1", torch = "2.8.0", whl_src = "128" },
    { cuda_version = "12.8.1", torch = "2.9.0", whl_src = "128" },
    { cuda_version = "12.8.1", torch = "2.9.1", whl_src = "128" },
    { cuda_version = "12.8.1", torch = "2.12.1", whl_src = "129" },
    { cuda_version = "12.8.1", torch = "2.13.0", whl_src = "129" },
    
    { cuda_version = "12.9.0", torch = "2.6.0", whl_src = "126" },
    { cuda_version = "12.9.0", torch = "2.7.1", whl_src = "128" },
    { cuda_version = "12.9.0", torch = "2.8.0", whl_src = "129" },
    # 2.9.x takes cu128 here: the cu129 torchvision is built without Blackwell
    # (nms on an sm_103 B300 has no kernel image), and cu129 ships no torchcodec
    # for 2.9 either. Same choice as 2.7.1 above.
    { cuda_version = "12.9.0", torch = "2.9.0", whl_src = "128" },
    { cuda_version = "12.9.0", torch = "2.9.1", whl_src = "128" },
    { cuda_version = "12.9.0", torch = "2.12.1", whl_src = "129" },
    { cuda_version = "12.9.0", torch = "2.13.0", whl_src = "129" },

    { cuda_version = "13.0.0", torch = "2.6.0", whl_src = "126" },
    { cuda_version = "13.0.0", torch = "2.7.1", whl_src = "128" },
    { cuda_version = "13.0.0", torch = "2.8.0", whl_src = "129" },
    { cuda_version = "13.0.0", torch = "2.9.0", whl_src = "130" },
    { cuda_version = "13.0.0", torch = "2.9.1", whl_src = "130" },
    { cuda_version = "13.0.0", torch = "2.12.0", whl_src = "130" },
    { cuda_version = "13.0.0", torch = "2.12.1", whl_src = "130" },
    { cuda_version = "13.0.0", torch = "2.13.0", whl_src = "130" },
    # 2.15 publishes no cu130 wheels. The cu132 wheels run on any CUDA 13
    # driver (>= 580) through minor version compatibility — torch brings its
    # own CUDA 13.2.2 runtime from pip — so this image runs on the same hosts
    # as the other CUDA 13.0 images. Same substitution as cu129 on 12.8.1.
    { cuda_version = "13.0.0", torch = "2.15.0", whl_src = "132" },
    # 2.16 ships no cu130 wheels (same as 2.15); the cu132 wheels run on any
    # CUDA 13 driver (>= 580) via minor version compatibility, so this image
    # runs on the same hosts as the other CUDA 13.0 images.
    { cuda_version = "13.0.0", torch = "2.16.0", whl_src = "132" },

    { cuda_version = "13.2.0", torch = "2.6.0", whl_src = "126" },
    { cuda_version = "13.2.0", torch = "2.7.1", whl_src = "128" },
    { cuda_version = "13.2.0", torch = "2.8.0", whl_src = "129" },
    { cuda_version = "13.2.0", torch = "2.9.0", whl_src = "130" },
    { cuda_version = "13.2.0", torch = "2.9.1", whl_src = "130" },
    # audio_index: torchaudio has no cu132 build, and its import-time check
    # compares the CUDA minor version, so a cu130 wheel refuses to load beside
    # cu132 torch. The +cpu wheel skips the check, at the cost of torchaudio's
    # own CUDA kernels (README). Defaults to the torch index everywhere else.
    { cuda_version = "13.2.0", torch = "2.12.0", whl_src = "132", audio_index = "cpu" },
    { cuda_version = "13.2.0", torch = "2.12.1", whl_src = "132", audio_index = "cpu" },
    { cuda_version = "13.2.0", torch = "2.13.0", whl_src = "132", audio_index = "cpu" },
    { cuda_version = "13.2.0", torch = "2.15.0", whl_src = "132" },
    # torchaudio 2.11.1 has a cu132 wheel, so no audio_index=cpu here (as 2.15).
    { cuda_version = "13.2.0", torch = "2.16.0", whl_src = "132" },

    # There is no cu133 index, so 13.3 takes cu132 (torch brings its own CUDA
    # 13.2 runtime; nvcc 13.3 builds extensions). Only 2.12 and later: the
    # older versions sit on cu126-cu130 wheels and gain nothing from 13.3.
    { cuda_version = "13.3.1", torch = "2.12.0", whl_src = "132", audio_index = "cpu" },
    { cuda_version = "13.3.1", torch = "2.12.1", whl_src = "132", audio_index = "cpu" },
    { cuda_version = "13.3.1", torch = "2.13.0", whl_src = "132", audio_index = "cpu" },
    { cuda_version = "13.3.1", torch = "2.15.0", whl_src = "132" },
    { cuda_version = "13.3.1", torch = "2.16.0", whl_src = "132" },
  ]
}

variable "COMPATIBLE_BUILDS" {
  default = flatten([
    for combo in CUDA_TORCH_COMBINATIONS : [
      for cuda in CUDA_VERSIONS : [
        for ubuntu in UBUNTU_VERSIONS : {
          ubuntu_version = ubuntu.version
          ubuntu_name    = ubuntu.name
          cuda_version   = cuda.version
          cuda_code      = replace(cuda.version, ".", "")
          wheel_src      = combo.whl_src
          torch          = combo.torch
          torch_code     = replace(combo.torch, ".", "")
          torch_vision   = lookup(TORCH_META[combo.torch], "torchvision", "")
          torch_audio    = lookup(TORCH_META[combo.torch], "torchaudio", combo.torch)
          torch_codec    = lookup(TORCH_META[combo.torch], "torchcodec", "")
          # codec_src: override when torch's own index has no torchcodec for
          # that version. Unused right now; kept because it has been needed.
          codec_src      = lookup(combo, "codec_src", combo.whl_src)
          audio_index    = lookup(combo, "audio_index", "cu${combo.whl_src}")
          nixl           = lookup(TORCH_META[combo.torch], "nixl", "")
        } if cuda.version == combo.cuda_version && contains(cuda.ubuntu, ubuntu.version)
      ]
    ]
  ])
}

group "dev" {
  targets = ["pytorch-ubuntu2404-cu1300-torch2150"]
}

group "default" {
  targets = [
    for build in COMPATIBLE_BUILDS:
      "pytorch-${build.ubuntu_name}-cu${replace(build.cuda_version, ".", "")}-torch${build.torch_code}"
  ]
}

# Per-CUDA-major groups so CI can shard the matrix across separate runners.
# Bake does not expand glob patterns in target arguments, so we need explicit
# groups (or full target names) — globs only work via `--list` / `--print`.
group "cu1281" {
  targets = [
    for build in COMPATIBLE_BUILDS:
      "pytorch-${build.ubuntu_name}-cu${build.cuda_code}-torch${build.torch_code}"
      if build.cuda_code == "1281"
  ]
}

group "cu1290" {
  targets = [
    for build in COMPATIBLE_BUILDS:
      "pytorch-${build.ubuntu_name}-cu${build.cuda_code}-torch${build.torch_code}"
      if build.cuda_code == "1290"
  ]
}

group "cu1300" {
  targets = [
    for build in COMPATIBLE_BUILDS:
      "pytorch-${build.ubuntu_name}-cu${build.cuda_code}-torch${build.torch_code}"
      if build.cuda_code == "1300"
  ]
}

group "cu1320" {
  targets = [
    for build in COMPATIBLE_BUILDS:
      "pytorch-${build.ubuntu_name}-cu${build.cuda_code}-torch${build.torch_code}"
      if build.cuda_code == "1320"
  ]
}

group "cu1331" {
  targets = [
    for build in COMPATIBLE_BUILDS:
      "pytorch-${build.ubuntu_name}-cu${build.cuda_code}-torch${build.torch_code}"
      if build.cuda_code == "1331"
  ]
}

target "pytorch-base" {
  inherits = ["_oci-labels"]
  context = "official-templates/pytorch"
  dockerfile = "Dockerfile"
  platforms = ["linux/amd64"]
  contexts = {
    requirements = "official-templates/pytorch"
  }
  labels = {
    "org.opencontainers.image.title"       = "Runpod PyTorch"
    "org.opencontainers.image.description" = "Runpod PyTorch image: runpod/base plus a CUDA-matched PyTorch/torchvision/torchaudio stack."
  }
}

target "pytorch-matrix" {
  matrix = {
    build = COMPATIBLE_BUILDS
  }
  
  name = "pytorch-${build.ubuntu_name}-cu${build.cuda_code}-torch${build.torch_code}"
  
  inherits = ["pytorch-base"]
  
  args = {
    BASE_IMAGE = "runpod/base${BASE_REPO_SUFFIX}:${BASE_VERSION}-cuda${build.cuda_code}-${build.ubuntu_name}"
    WHEEL_SRC = build.wheel_src
    TORCH = "torch==${build.torch}${build.torch_vision != "" ? " torchvision==${build.torch_vision}" : ""}"
    TORCHAUDIO = build.torch_audio != "" ? "torchaudio==${build.torch_audio}" : ""
    AUDIO_INDEX = build.audio_index
    TORCHCODEC = build.torch_codec != "" ? "torchcodec==${build.torch_codec}" : ""
    CODEC_SRC = build.codec_src
    # Both packages carry the same version: `nixl` is the import-time
    # dispatcher, nixl-cuXX the backend for torch's CUDA major (whl_src).
    NIXL = build.nixl != "" ? "nixl==${build.nixl} nixl-cu${substr(build.wheel_src, 0, 2)}==${build.nixl}" : ""
  }
  
  tags = [
    "runpod/pytorch${REPO_SUFFIX}:${RELEASE_VERSION}${RELEASE_SUFFIX}-cu${build.cuda_code}-torch${build.torch_code}-${build.ubuntu_name}",
  ]
}
