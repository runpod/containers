ARG BASE_IMAGE=non-existing
FROM ${BASE_IMAGE}

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# Install runpodctl for pod management (scaling up GPUs)
ARG RUNPODCTL_VERSION=v3.1.1
ARG RUNPODCTL_SHA256=0d70f2d2317c9687aeb491d1f58c0e013b4ae8ff643b9e4794857ee2f5934a9a
RUN wget -q --https-only --secure-protocol=TLSv1_2 --max-redirect=3 \
    -O /tmp/runpodctl.tar.gz \
    "https://github.com/runpod/runpodctl/releases/download/${RUNPODCTL_VERSION}/runpodctl-linux-amd64.tar.gz" && \
    echo "${RUNPODCTL_SHA256}  /tmp/runpodctl.tar.gz" | sha256sum -c - && \
    tar -xz -C /usr/local/bin -f /tmp/runpodctl.tar.gz runpodctl && \
    rm /tmp/runpodctl.tar.gz

# Clone autoresearch to /opt (safe from volume mounts). Pinned to a commit so
# a rebuild reproduces the image instead of picking up new upstream work.
ARG AUTORESEARCH_REF=ad96a7767a70de8d79b84c97963aa80aa8b03df3
RUN git init -q -b master /opt/autoresearch && \
    git -C /opt/autoresearch remote add origin https://github.com/runpod/autoresearch.git && \
    git -C /opt/autoresearch fetch -q --depth 1 origin "${AUTORESEARCH_REF}" && \
    git -C /opt/autoresearch checkout -q -B master FETCH_HEAD

WORKDIR /opt/autoresearch

# Install Python dependencies.
# --frozen: install exactly from uv.lock, no resolver run.
# --no-build: refuse source distributions — `setup.py` can execute arbitrary code during install, and we want only pre-built, audited wheels.
RUN --mount=type=cache,target=/root/.cache/uv,sharing=locked \
    export UV_CACHE_DIR=/root/.cache/uv UV_LINK_MODE=copy UV_HTTP_TIMEOUT=1000 && \
    uv sync --frozen --no-build && \
    uv run --frozen --no-build prepare.py # Download data and train tokenizer (~2 min)

# nvidia/cuda sets LD_LIBRARY_PATH=/usr/local/cuda/lib64, which outranks the
# venv torch's RUNPATH. On the 12.9 base that pairs torch's cuBLAS 12.8 with
# the system cuBLASLt 12.9, and every bf16 matmul fails with
# CUBLAS_STATUS_INVALID_VALUE. Empty, torch loads its own pair; the system
# CUDA libraries stay reachable through ldconfig.
ENV LD_LIBRARY_PATH=

# On first boot: copy source files to /workspace (lightweight, persists edits)
# and symlink .venv back to /opt (12GB, stays on fast container layer)
COPY pre_start.sh /pre_start.sh

# tini comes from runpod/base, with -s because a Runpod Pod does not start the
# entrypoint as PID 1. start.sh stays inside the ENTRYPOINT so a container start
# command is its arguments, and this resets the CMD inherited from base.
ENTRYPOINT ["/usr/bin/tini", "-s", "-g", "--", "/start.sh"]
