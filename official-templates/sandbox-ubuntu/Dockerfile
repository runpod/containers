# Curated default image for Runpod Sandboxes. Deliberately ships no nginx or
# Jupyter: commands are executed from outside the container, and the image has
# to pass gVisor suitability validation to be marked isSandbox. sshd is
# installed but runs only in a sandbox created with startSsh (see
# sandbox-entrypoint.sh).
ARG BASE_IMAGE=non-existing
FROM ${BASE_IMAGE}

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# ARG, not ENV — an interactive `apt` in the sandbox should behave normally.
ARG DEBIAN_FRONTEND=noninteractive

ENV LANG=C.UTF-8
ENV LC_ALL=C.UTF-8
ENV PYTHONUNBUFFERED=1
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
# 26.04's system Python is externally managed; without this every `pip install`
# in a sandbox fails.
ENV PIP_BREAK_SYSTEM_PACKAGES=1

# Install. apt-get upgrade also pulls the patched ca-certificates
# (CON-1869: drops emSign root, CVE-2026-111943) and glibc (CVE-2026-136270).
# The build cache keeps this layer, so a cached upgrade can predate a security
# release; the floor check fails the build instead, and raising a floor re-runs
# the layer.
RUN apt-get update --yes && \
    apt-get upgrade --yes && \
    apt-get install --yes --no-install-recommends \
    build-essential ca-certificates curl git jq less openssh-client openssh-server \
    python-is-python3 python3 python3-dev python3-pip python3-venv ripgrep rsync \
    sudo tini tmux unzip wget xz-utils zip zstd && \
    for floor in libc6=2.43-2ubuntu2.8 passwd=1:4.17.4-2ubuntu3.2 login.defs=1:4.17.4-2ubuntu3.2; do \
        pkg="${floor%%=*}" && min="${floor#*=}" && \
        cur="$(dpkg-query -W -f='${Version}' "$pkg")" && \
        if ! dpkg --compare-versions "$cur" ge "$min"; then echo "$pkg $cur < $min"; exit 1; fi; \
    done && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/* && \
    rm -f /etc/ssh/ssh_host_*

# Canonical's service manager, dropped into the base image outside dpkg, so
# there is no package to purge. tini is pid 1 and nothing invokes it, but its
# Go stdlib carries 13 findings (2 CRITICAL) with no fixed build in 26.04.
RUN rm -rf /usr/bin/pebble /var/lib/pebble

# 26.04 builds tar against openat2 with no fallback, and gVisor does not
# implement that call (google/gvisor#14451), so `tar -x` fails in a sandbox.
# The 24.04 build is the same 1.35 and works. Drop once the runtime catches up.
ARG TAR_DEB=tar_1.35+dfsg-3ubuntu0.5_amd64.deb
ARG TAR_DEB_SHA256=179af9f65a1823b510bd298b4007b7948b339c939e5e2bd48c1d441051c4d8ef
RUN curl -fsSL --proto '=https' --tlsv1.2 -o "/tmp/${TAR_DEB}" \
        "https://archive.ubuntu.com/ubuntu/pool/main/t/tar/${TAR_DEB}" && \
    echo "${TAR_DEB_SHA256}  /tmp/${TAR_DEB}" | sha256sum -c - && \
    dpkg -i "/tmp/${TAR_DEB}" && \
    apt-mark hold tar && \
    rm "/tmp/${TAR_DEB}"

# Node from the official tarball rather than apt: Ubuntu's `npm` pulls in a
# vendored node-* tree (babel, handlebars, pacote) old enough to fail the
# HIGH/CRITICAL gate. 24 is the current LTS and the first line whose bundled
# npm carries a patched pacote.
ARG NODE_VERSION=24.24.0
ARG NODE_SHA256=e18f625c59096773a08eabc889e41a9b44a265478ca3ad36441b66f8216dde17
RUN curl -fsSL --proto '=https' --tlsv1.2 -o /tmp/node.tar.xz \
        "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz" && \
    echo "${NODE_SHA256}  /tmp/node.tar.xz" | sha256sum -c - && \
    tar -xJf /tmp/node.tar.xz -C /usr/local --strip-components=1 \
        --exclude=CHANGELOG.md --exclude=LICENSE --exclude=README.md && \
    rm /tmp/node.tar.xz && \
    node --version && npm --version

# Pinned by digest, not just by tag — a warm pool is keyed on the image, so an
# upstream rebuild or a re-pushed tag would silently split the pool.
COPY --from=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /uvx /usr/local/bin/

# Ubuntu images since 24.04 ship a stock `ubuntu` account on uid 1000; drop it
# so the sandbox user owns the conventional uid.
RUN if id ubuntu &>/dev/null; then userdel --remove ubuntu; fi && \
    useradd --create-home --shell /bin/bash --uid 1000 user && \
    echo "user ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/user && \
    chmod 0440 /etc/sudoers.d/user

COPY sshd-sandbox.conf /etc/ssh/sshd_config.d/sandbox.conf
COPY --chmod=755 sandbox-entrypoint.sh /usr/local/bin/sandbox-entrypoint
COPY sandbox-ssh-env.sh /usr/local/lib/sandbox-ssh-env.sh

USER user
WORKDIR /home/user

# Commands are exec'd into a long-lived sandbox, and whatever they orphan gets
# reparented to pid 1. `sleep` never reaps, so tini runs as pid 1 instead and
# forwards signals to the whole group on teardown.
ENTRYPOINT ["/usr/bin/tini", "-g", "--", "/usr/local/bin/sandbox-entrypoint"]
CMD ["sleep", "infinity"]
