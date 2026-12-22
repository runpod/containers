ARG BASE_IMAGE=non-existing
FROM ${BASE_IMAGE}

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# Cycles' OptiX backend loads the driver's libnvoptix and libnvidia-rtcore, and
# Blender's GPU backend (Vulkan) the NVIDIA graphics driver. The container
# toolkit mounts those only with the `graphics` capability; CUDA images default
# to `compute,utility`. `video` and `display` are left out: nothing uses them.
ENV NVIDIA_DRIVER_CAPABILITIES=compute,utility,graphics

# The X11 client libraries Blender links against, and Xvfb, the virtual display
# the MCP add-on's Blender runs on (see scripts/start.sh). libegl-mesa0 is the
# EGL vendor start.sh pins Xvfb to.
RUN apt-get update --yes && \
    apt-get install --yes --no-install-recommends \
        xvfb xauth libxi6 libxkbcommon0 libxkbcommon-x11-0 libsm6 libxrender1 \
        libxxf86vm1 libxfixes3 libxrandr2 libgl1 libegl1 libegl-mesa0 && \
    test -f /usr/share/glvnd/egl_vendor.d/50_mesa.json && \
    rm -rf /var/lib/apt/lists/*

# shadow (login, passwd; CVE-2026-150246, HIGH) is fixed in noble-security after
# runpod/base 3.1.0 was built. Upgrade it from the live archive until a base
# release carries the fix, then drop this layer.
RUN . /etc/os-release && \
    case "${VERSION_ID}" in \
      24.04) floor="1:4.13+dfsg1-4ubuntu3.4" ;; \
      26.04) floor="1:4.17.4-2ubuntu3.2" ;; \
      *) echo "no shadow floor for ${VERSION_ID}" && exit 1 ;; \
    esac && \
    printf 'deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg snapshot=no] %s %s main universe\n' \
      http://archive.ubuntu.com/ubuntu "${VERSION_CODENAME}" \
      http://archive.ubuntu.com/ubuntu "${VERSION_CODENAME}-updates" \
      http://security.ubuntu.com/ubuntu "${VERSION_CODENAME}-security" > /tmp/fixes.list && \
    apt_fix=(-o Dir::Etc::SourceList=/tmp/fixes.list -o Dir::Etc::SourceParts=-) && \
    apt-get "${apt_fix[@]}" update && \
    apt-get "${apt_fix[@]}" install --yes --only-upgrade --no-install-recommends login passwd && \
    rm -rf /tmp/fixes.list /var/lib/apt/lists/* && \
    for pkg in login passwd; do \
      cur="$(dpkg-query -W -f='${Version}' "$pkg")"; \
      if ! dpkg --compare-versions "$cur" ge "$floor"; then echo "$pkg $cur < $floor"; exit 1; fi; \
    done

# The official Linux build, pinned by version and checksum, in /opt so a
# network volume mounted over /workspace does not hide it. The checksum is for
# the x86_64 tarball, the only platform the bake file builds (linux/amd64).
ARG TARGETARCH
ARG BLENDER_VERSION
ARG BLENDER_SHA256
RUN if [ "${TARGETARCH:-amd64}" != "amd64" ]; then \
        echo "Only linux/amd64 is supported (BLENDER_SHA256 is for linux-x64), got ${TARGETARCH}" >&2; \
        exit 1; \
    fi && \
    : "${BLENDER_VERSION:?set BLENDER_VERSION}" "${BLENDER_SHA256:?set BLENDER_SHA256}" && \
    wget -q --https-only --secure-protocol=TLSv1_2 --max-redirect=3 -O /tmp/blender.tar.xz \
        "https://download.blender.org/release/Blender${BLENDER_VERSION%.*}/blender-${BLENDER_VERSION}-linux-x64.tar.xz" && \
    echo "${BLENDER_SHA256}  /tmp/blender.tar.xz" | sha256sum -c - && \
    mkdir -p /opt/blender && \
    tar -xJf /tmp/blender.tar.xz -C /opt/blender --strip-components=1 && \
    rm /tmp/blender.tar.xz && \
    /opt/blender/blender --version | head -1 | grep -qx "Blender ${BLENDER_VERSION}"

# Fixed urllib3, setuptools and docutils for the Python Blender bundles (see the file).
COPY blender-python.txt /tmp/blender-python.txt
RUN set -- /opt/blender/"${BLENDER_VERSION%.*}"/python/bin/python3.[0-9]* && \
    test -x "$1" && \
    "$1" -m pip install --no-cache-dir --no-deps --require-hashes -r /tmp/blender-python.txt && \
    "$1" -c "import requests, urllib3, docutils; print('Blender Python urllib3', urllib3.__version__, 'docutils', docutils.__version__)" && \
    rm /tmp/blender-python.txt

# The MCP server and the Serverless handler, in their own venv. Hash-locked:
# see requirements.in for how to re-lock.
COPY requirements.txt /opt/runpod/blender/requirements.txt
RUN python3.12 -m venv /opt/runpod/blender/venv && \
    /opt/runpod/blender/venv/bin/pip install --no-cache-dir --require-hashes \
        -r /opt/runpod/blender/requirements.txt

# Every Blender process loads add-ons and startup scripts from here as well as
# its own: runpod_gpu.py puts Cycles on the GPU, and blender_mcp is the add-on
# the MCP server talks to. Telemetry is off for both the add-on and the server,
# and so is the add-on's check for a newer addon.py on GitHub main, which a UI
# Blender (the Pod's, on Xvfb) runs at every start and which would offer to
# replace the pinned add-on with it.
ENV BLENDER_SYSTEM_SCRIPTS=/opt/runpod/blender/blender-scripts \
    DISABLE_TELEMETRY=true \
    BLENDERMCP_NO_UPDATE_CHECK=1
COPY blender-scripts /opt/runpod/blender/blender-scripts
COPY --chmod=0644 scripts/runpod_blender_auth.py scripts/runpod_blender_mcp.py \
    scripts/runpod_blender_job.py scripts/handler.py scripts/render_job.py \
    scripts/runpod_blender_addon.py /opt/runpod/blender/
COPY --chmod=0755 scripts/start.sh /opt/runpod/blender/start.sh
COPY --chmod=0755 scripts/blender /usr/local/bin/blender

# The add-on comes out of the same mcp-for-blender wheel as the server, so the
# two always match. Then fail the build here, not in a Pod, if an upgrade broke
# the server wrapper (a tool it allows is gone, an SDK hook moved), renamed the
# add-on's update-check switch, or the add-on or runpod_gpu no longer loads in
# this Blender, also without the image's ENV, as over non-interactive SSH (see
# scripts/blender).
RUN addon="$(/opt/runpod/blender/venv/bin/python -c 'import blender_mcp, pathlib; print(pathlib.Path(blender_mcp.__file__).parent / "bundled/addon.py")')" && \
    grep -q '^ADDON_UPDATE_CHECK_ENV = "BLENDERMCP_NO_UPDATE_CHECK"$' "$addon" && \
    mkdir -p "${BLENDER_SYSTEM_SCRIPTS}/addons" && \
    install -m 0644 "$addon" "${BLENDER_SYSTEM_SCRIPTS}/addons/blender_mcp.py" && \
    PYTHONPATH=/opt/runpod/blender /opt/runpod/blender/venv/bin/python \
        /opt/runpod/blender/runpod_blender_mcp.py --check && \
    env -u BLENDER_SYSTEM_SCRIPTS -u DISABLE_TELEMETRY -u BLENDERMCP_NO_UPDATE_CHECK \
        blender -b --factory-startup --addons blender_mcp --python-exit-code 1 --python-expr \
        'import addon_utils, os, sys, runpod_gpu; loaded = addon_utils.check("blender_mcp")[1]; quiet = os.environ.get("BLENDERMCP_NO_UPDATE_CHECK") == "1"; print("blender_mcp loaded:", loaded, "update check off:", quiet); sys.exit(0 if loaded and quiet else 1)'

EXPOSE 8000

# tini comes from runpod/base, with -s because a Runpod Pod does not start the
# entrypoint as PID 1. start.sh stays inside the ENTRYPOINT so a container start
# command is its arguments, and this resets the CMD inherited from base.
ENTRYPOINT ["/usr/bin/tini", "-s", "-g", "--", "/opt/runpod/blender/start.sh"]
