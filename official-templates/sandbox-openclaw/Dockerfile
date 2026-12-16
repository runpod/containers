# OpenClaw sandbox template. The upstream image already ships Node 24, the
# `openclaw` CLI on PATH, git, curl, an ssh client and tini on Debian
# bookworm, so this layer only adds what a Runpod sandbox needs on top.
ARG BASE_IMAGE=non-existing
FROM ${BASE_IMAGE}

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

ARG DEBIAN_FRONTEND=noninteractive

USER root

# Install. apt-get upgrade also pulls the patched ca-certificates
# (CON-1869: drops emSign root, CVE-2026-111943), OpenSSL and glibc
# (CVE-2026-84243, CVE-2026-136270). The build cache keeps this layer, so a
# cached upgrade can predate a security release; the floor check fails the
# build instead, and raising a floor re-runs the layer.
RUN apt-get update --yes && \
    apt-get upgrade --yes && \
    apt-get install --yes --no-install-recommends \
    build-essential jq less python3-pip ripgrep tmux unzip wget zip zstd sudo && \
    for floor in libssl3t64=3.5.10-1~deb13u1 libc6=2.41-12+deb13u6; do \
        pkg="${floor%%=*}" && min="${floor#*=}" && \
        cur="$(dpkg-query -W -f='${Version}' "$pkg")" && \
        if ! dpkg --compare-versions "$cur" ge "$min"; then echo "$pkg $cur < $min"; exit 1; fi; \
    done && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

# Chromium's shared libraries, but not Chromium: a baked browser goes stale and
# cannot be patched, while `playwright install chromium` downloads a current one
# and then fails to start without these. They are what `--with-deps` would fetch
# through apt, which a sandbox has no root for.
RUN apt-get update --yes && \
    apt-get install --yes --no-install-recommends \
    fonts-liberation libasound2 libatk-bridge2.0-0 libatk1.0-0 libatspi2.0-0 \
    libcairo2 libcups2 libdbus-1-3 libdrm2 libgbm1 libglib2.0-0 libnspr4 \
    libnss3 libpango-1.0-0 libx11-6 libxcb1 libxcomposite1 libxdamage1 \
    libxext6 libxfixes3 libxkbcommon0 libxrandr2 && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

# Upstream's Node 24.22.1 carries HIGH advisories fixed in 24.22.3; we pin the
# latest 24 LTS (itself a security release). Only the binary is swapped for the
# official build of the same line; upstream's npm and corepack stay. A newer
# upstream Node is kept, so a later OpenClaw bump never downgrades it. Drop this
# once an upstream release ships Node >= 24.24.0.
ARG NODE_VERSION=24.24.0
ARG NODE_SHA256=dde10a3a9dc4b3a942ecd0aef322dd9ed3ad869eebe7988cfba8101efd6ea937
RUN have="$(node --version)" && have="${have#v}" && \
    if [ "$(printf '%s\n' "${NODE_VERSION}" "${have}" | sort -V | head -n 1)" = "${NODE_VERSION}" ]; then \
        echo "upstream Node ${have} >= ${NODE_VERSION}, keeping it"; \
    else \
        curl -fsSL --proto '=https' --tlsv1.2 -o /tmp/node.tar.gz \
            "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.gz" && \
        echo "${NODE_SHA256}  /tmp/node.tar.gz" | sha256sum -c - && \
        tar -xzf /tmp/node.tar.gz -C /usr/local --strip-components=1 \
            "node-v${NODE_VERSION}-linux-x64/bin/node" && \
        rm /tmp/node.tar.gz && \
        test "$(node --version)" = "v${NODE_VERSION}"; \
    fi

# Upstream runs as `node` with no route to root, so nothing can be installed
# from inside a sandbox.
RUN echo "node ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/node && \
    chmod 0440 /etc/sudoers.d/node

# Debian 12 marks the system Python externally managed.
ENV PIP_BREAK_SYSTEM_PACKAGES=1
ENV PIP_DISABLE_PIP_VERSION_CHECK=1

USER node

# Without this the gateway refuses to serve and the container reports
# unhealthy forever, since a sandbox is never claimed with credentials in
# hand. `--allow-unconfigured` would also start it, but upstream marks that
# flag dev-only and it repairs nothing.
RUN openclaw config set gateway.mode local

# ENTRYPOINT, HEALTHCHECK and WORKDIR are left exactly as upstream: pid 1 is
# still their tini, and both the command below and the healthcheck resolve
# relative to /app, so moving WORKDIR would break them.
#
# CMD only adds --bind: inside a container the gateway defaults to 0.0.0.0 and
# then refuses to start unauthenticated, which a sandbox can never satisfy at
# boot. Bound to loopback it serves the exec'd `openclaw` CLI straight away;
# exposing the Control UI means setting a token first, which is the user's
# call once they have one.
CMD ["node", "openclaw.mjs", "gateway", "--bind", "loopback"]
