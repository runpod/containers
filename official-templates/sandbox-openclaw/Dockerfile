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
    build-essential jq less openssh-server python3-pip ripgrep rsync tmux \
    unzip wget zip zstd sudo && \
    for floor in libssl3t64=3.5.10-1~deb13u1 libc6=2.41-12+deb13u6; do \
        pkg="${floor%%=*}" && min="${floor#*=}" && \
        cur="$(dpkg-query -W -f='${Version}' "$pkg")" && \
        if ! dpkg --compare-versions "$cur" ge "$min"; then echo "$pkg $cur < $min"; exit 1; fi; \
    done && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/* && \
    rm -f /etc/ssh/ssh_host_*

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

# Upstream's own Node is used as-is. Node before 24.22.3 carries HIGH
# advisories, so an OpenClaw release that ships one fails here instead of
# shipping it.
ARG NODE_MIN_VERSION=24.22.3
RUN have="$(node --version)" && have="${have#v}" && \
    if [ "$(printf '%s\n' "${NODE_MIN_VERSION}" "${have}" | sort -V | head -n 1)" != "${NODE_MIN_VERSION}" ]; then \
        echo "upstream Node ${have} is older than ${NODE_MIN_VERSION}" >&2; exit 1; \
    fi && \
    echo "upstream Node ${have} >= ${NODE_MIN_VERSION}"

# domutils 4.0.2 in upstream's pnpm store carries two HIGH advisories
# (GHSA-42h4-gpjh-8xhf, GHSA-67qx-9g9r-35qr), fixed in 4.1.0; upstream's
# lockfile has not moved yet (main still pins 4.0.2). Unlike the /app packages
# in the Grype ignore file, the fix is within every consumer's range (^4.0.2),
# and 4.1.1 is the newest release whose own dependency ranges still match the
# store (dom-serializer ^3.0.0), so only this package's files change and its
# store links stay as upstream resolved them. The 3.2.2 copy has no fixed 3.x
# and stays in the ignore file. Skipped once a release no longer ships 4.0.2;
# drop it then.
ARG DOMUTILS_VERSION=4.1.1
ARG DOMUTILS_SHA256=6d6e4cc6729b30991392021e23fc39274ef4fab4f5d4e7417de2c0d4cb5f0a1b
RUN dir=/app/node_modules/.pnpm/domutils@4.0.2/node_modules/domutils && \
    if [ -d "$dir" ]; then \
        owner="$(stat -c %u:%g "$dir")" && \
        curl -fsSL --proto '=https' --tlsv1.2 -o /tmp/domutils.tgz \
            "https://registry.npmjs.org/domutils/-/domutils-${DOMUTILS_VERSION}.tgz" && \
        echo "${DOMUTILS_SHA256}  /tmp/domutils.tgz" | sha256sum -c - && \
        find "$dir" -mindepth 1 -delete && \
        tar -xzf /tmp/domutils.tgz -C "$dir" --strip-components=1 --no-same-owner && \
        chown -R "$owner" "$dir" && \
        rm /tmp/domutils.tgz && \
        test "$(node -p "require('$dir/package.json').version")" = "${DOMUTILS_VERSION}"; \
    else \
        echo "domutils 4.0.2 no longer in upstream's store, nothing to replace"; \
    fi

# parse5 8.0.1, a direct dependency of OpenClaw (HTML previews of session
# files, generated SVG), throws an uncaught RangeError on two consecutive low
# surrogates (GHSA-wp8c-jm64-5g84), which can take down the gateway and with it
# the sandbox. Fixed in 8.1.1, within the ^8.0.1 its consumers ask for, but
# 8.1.1 needs entities ^9 and the store links entities 8. So 8.1.1 replaces the
# 8.0.1 files and gets its own entities 9.0.0, linked from parse5 only; every
# other entities consumer keeps 8. Skipped once a release no longer ships
# parse5 8.0.1; drop it then.
ARG PARSE5_VERSION=8.1.1
ARG PARSE5_SHA256=d5de6c6b89fb1bd6574cb236d19a19f6635a6630e41f127a88b72c177f6ca321
ARG ENTITIES_VERSION=9.0.0
ARG ENTITIES_SHA256=f93f36ae30dbc07243b5ca8e060dee3713fc60968a9475715606c54fa48b48d9
RUN store=/app/node_modules/.pnpm && \
    dir="$store/parse5@8.0.1/node_modules/parse5" && \
    entities="$store/entities@${ENTITIES_VERSION}/node_modules/entities" && \
    if [ -d "$dir" ]; then \
        owner="$(stat -c %u:%g "$dir")" && \
        curl -fsSL --proto '=https' --tlsv1.2 -o /tmp/parse5.tgz \
            "https://registry.npmjs.org/parse5/-/parse5-${PARSE5_VERSION}.tgz" && \
        curl -fsSL --proto '=https' --tlsv1.2 -o /tmp/entities.tgz \
            "https://registry.npmjs.org/entities/-/entities-${ENTITIES_VERSION}.tgz" && \
        echo "${PARSE5_SHA256}  /tmp/parse5.tgz" | sha256sum -c - && \
        echo "${ENTITIES_SHA256}  /tmp/entities.tgz" | sha256sum -c - && \
        mkdir -p "$entities" && \
        tar -xzf /tmp/entities.tgz -C "$entities" --strip-components=1 --no-same-owner && \
        find "$dir" -mindepth 1 -delete && \
        tar -xzf /tmp/parse5.tgz -C "$dir" --strip-components=1 --no-same-owner && \
        ln -sfn "../../entities@${ENTITIES_VERSION}/node_modules/entities" "$store/parse5@8.0.1/node_modules/entities" && \
        chown -R "$owner" "$dir" "$store/entities@${ENTITIES_VERSION}" && \
        chown -h "$owner" "$store/parse5@8.0.1/node_modules/entities" && \
        rm /tmp/parse5.tgz /tmp/entities.tgz && \
        test "$(node -p "require('$dir/package.json').version")" = "${PARSE5_VERSION}" && \
        test "$(node -p "require('$store/parse5@8.0.1/node_modules/entities/package.json').version")" = "${ENTITIES_VERSION}"; \
    else \
        echo "parse5 8.0.1 no longer in upstream's store, nothing to replace"; \
    fi

# Upstream runs as `node` with no route to root, so nothing can be installed
# from inside a sandbox.
RUN echo "node ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/node && \
    chmod 0440 /etc/sudoers.d/node

COPY --from=sandbox-ubuntu sshd-sandbox.conf /etc/ssh/sshd_config.d/sandbox.conf
COPY --from=sandbox-ubuntu --chmod=755 sandbox-entrypoint.sh /usr/local/bin/sandbox-entrypoint
COPY --from=sandbox-ubuntu sandbox-ssh-env.sh /usr/local/lib/sandbox-ssh-env.sh

# Debian 12 marks the system Python externally managed.
ENV PIP_BREAK_SYSTEM_PACKAGES=1
ENV PIP_DISABLE_PIP_VERSION_CHECK=1

USER node

# Without this the gateway refuses to serve and the container reports
# unhealthy forever, since a sandbox is never claimed with credentials in
# hand. `--allow-unconfigured` would also start it, but upstream marks that
# flag dev-only and it repairs nothing.
RUN openclaw config set gateway.mode local

# HEALTHCHECK and WORKDIR are left exactly as upstream: the command below and
# the healthcheck resolve relative to /app, so moving WORKDIR would break them.
#
# ENTRYPOINT is upstream's with sandbox-entrypoint (sshd, only with startSsh)
# put in front of their docker-entrypoint.mjs; pid 1 is still their tini. CI
# fails when an OpenClaw bump changes upstream's, so update both together.
ENTRYPOINT ["tini", "-s", "--", "/usr/local/bin/sandbox-entrypoint", "node", "/app/docker-entrypoint.mjs"]

# CMD only adds --bind: inside a container the gateway defaults to 0.0.0.0 and
# then refuses to start unauthenticated, which a sandbox can never satisfy at
# boot. Bound to loopback it serves the exec'd `openclaw` CLI straight away;
# exposing the Control UI means setting a token first, which is the user's
# call once they have one.
CMD ["node", "openclaw.mjs", "gateway", "--bind", "loopback"]
