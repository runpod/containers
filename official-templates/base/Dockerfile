ARG BASE_IMAGE=non-existing
ARG UBUNTU_VERSION=non-existing

# ── Slurm builder ───
# Built on plain Ubuntu, not BASE_IMAGE: Slurm only depends on the Ubuntu
# release, so all CUDA variants of one release share a single cached build.
# This leaves out the NVML GPU plugin (AutoDetect=nvml), which the cluster's
# gres.conf does not use.
ARG SLURM_VERSION=26.05.2
ARG SLURM_SHA256=01151f233dde64d95cc4ca96931aea3d4a2cad372ed9ad86a8b9f6b674600c3b
FROM ubuntu:${UBUNTU_VERSION} AS slurm-builder
ARG SLURM_VERSION
ARG SLURM_SHA256
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
ENV DEBIAN_FRONTEND=noninteractive
# mk-build-deps installs the build deps from debian/control; debuild --no-lintian builds the .debs into /usr/src.
RUN apt-get update --yes && \
    apt-get install --yes --no-install-recommends \
        build-essential ca-certificates curl bzip2 fakeroot devscripts equivs && \
    curl -fsSL --proto '=https' --tlsv1.2 -o /tmp/slurm.tar.bz2 \
        "https://download.schedmd.com/slurm/slurm-${SLURM_VERSION}.tar.bz2" && \
    echo "${SLURM_SHA256}  /tmp/slurm.tar.bz2" | sha256sum -c - && \
    tar -xaf /tmp/slurm.tar.bz2 -C /usr/src
WORKDIR /usr/src/slurm-${SLURM_VERSION}
RUN mk-build-deps --install \
        --tool='apt-get -o Debug::pkgProblemResolver=yes --no-install-recommends --yes' \
        debian/control && \
    debuild --no-lintian -b -uc -us && \
    mkdir /slurm-debs && \
    cp /usr/src/*.deb /slurm-debs/

FROM ${BASE_IMAGE}

ARG RP_SKIP_PYTHON

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

ENV SHELL=/bin/bash
ENV PYTHONUNBUFFERED=True
ENV DEBIAN_FRONTEND=noninteractive

# Set the default workspace directory
ENV RP_WORKSPACE=/workspace

# This is respected by at least the following tools:
# * pip (https://pip.pypa.io/en/stable/topics/caching/#where-is-the-cache-stored)
# * uv (https://docs.astral.sh/uv/concepts/cache/#cache-directory)
# * Torch Hub (https://docs.pytorch.org/docs/main/hub.html#where-are-my-downloaded-models-saved)
# * huggingface_hub (https://huggingface.co/docs/huggingface_hub/main/en/package_reference/environment_variables#xdgcachehome)
# * virtualenv (https://github.com/pypa/virtualenv/blob/c8c4285104995d63859991f115534828add66457/src/virtualenv/app_data/__init__.py#L33, via platformdirs: https://platformdirs.readthedocs.io/en/latest/explanation.html#linux-unix)
ENV XDG_CACHE_HOME="${RP_WORKSPACE}"/.cache

# Faster transfer of models from the hub to the container
ENV HF_HUB_ENABLE_HF_TRANSFER=1
ENV HF_XET_HIGH_PERFORMANCE=1

# modern pip workarounds
ENV PIP_BREAK_SYSTEM_PACKAGES=1
ENV PIP_ROOT_USER_ACTION=ignore

# Set TZ and Locale
ENV TZ=Etc/UTC

WORKDIR /

RUN echo "en_US.UTF-8 UTF-8" > /etc/locale.gen

# Install.
# 26.04 dropped ATLAS (libopenblas-dev is the BLAS that replaces it) and
# libpostproc, which FFmpeg 8 removed. software-properties-common stays on 24.04
# only, as a user-facing tool: on 26.04 it pulls in python3-setuptools, whose
# vendored jaraco.context and wheel carry HIGH advisories with no fixed Ubuntu
# build. The build itself does not need it (deadsnakes is added by hand below).
# release_pkgs is split on purpose: it is a list of package names.
# apt and apt-utils are named explicitly so a security bump to them edits this
# line: `apt-get upgrade` alone is served from the cached layer (CVE-2026-109518).
# hadolint ignore=SC2086
RUN . /etc/os-release && \
    case "${VERSION_ID}" in \
      24.04) release_pkgs="libatlas-base-dev libpostproc-dev software-properties-common" ;; \
      *) release_pkgs="libopenblas-dev" ;; \
    esac && \
    apt-get update --yes && \
    apt-get upgrade --yes && \
    apt-get install --yes --no-install-recommends \
    apt apt-utils build-essential ca-certificates cifs-utils cmake curl dirmngr dnsutils ffmpeg \
    file gfortran git gpg gpg-agent inetutils-traceroute inotify-tools iputils-ping jq \
    libcap2-bin lsb-release libavcodec-dev libavfilter-dev libavformat-dev libblas-dev libffi-dev \
    libgl1 libhdf5-dev libjpeg-dev liblapack-dev libnuma-dev libpng-dev ${release_pkgs} \
    libsm6 libssl-dev libswscale-dev libtiff-dev libv4l-dev libx264-dev libxrender-dev \
    libxvidcore-dev lsof make mtr nano nfs-common nginx openssh-server rsync slurm-wlm \
    sudo tini tmux unzip vim wget zip zstd && \
    rm -f /etc/ssh/ssh_host_*_key /etc/ssh/ssh_host_*_key.pub && \
    rm -rf /var/lib/apt/lists/*

# CON-1869: CUDA bases pin apt to a snapshot that lags the emSign removal
# (CVE-2026-111943), and plain `apt-get upgrade` there only reaches the stale
# version. Pull the patched ca-certificates over https, checksum it, and install
# only when newer so we never downgrade a fresher one. Pinned .debs come from
# Launchpad, which keeps superseded builds; the archive pool keeps only the
# newest, so a pin there 404s as soon as Ubuntu ships the next update. Launchpad
# answers 503 in bursts, hence --retry.
RUN . /etc/os-release && \
    ver="20260816ubuntu0.${VERSION_ID}.1" && \
    deb="ca-certificates_${ver}_all.deb" && \
    case "${VERSION_ID}" in \
      24.04) sha=8a0a754aaafed72cc8efb8c1731808133284a84fbfc76a4fcc73fce9e01b4187 ;; \
      26.04) sha=5b6326f1932cfd7be57130561dc78192f09ed9f58bfbe6606ed0c50510c3b6cd ;; \
      *) echo "no pinned ca-certificates for ${VERSION_ID}" && exit 1 ;; \
    esac && \
    cur="$(dpkg-query -W -f='${Version}' ca-certificates 2>/dev/null || echo 0)" && \
    if dpkg --compare-versions "$cur" lt "$ver"; then \
      curl -fsSL --retry 5 --proto '=https' --tlsv1.2 -o "/tmp/${deb}" \
        "https://launchpad.net/ubuntu/+archive/primary/+files/${deb}" && \
      echo "${sha}  /tmp/${deb}" | sha256sum -c - && \
      dpkg -i "/tmp/${deb}" && rm "/tmp/${deb}"; \
    fi && \
    update-ca-certificates

# Same stale-snapshot problem for brotli (CVE-2026-111497, KEV): `apt-get
# upgrade` can't reach the patched libbrotli1. Pull it from Launchpad over
# https, checksum, and install only when newer.
RUN . /etc/os-release && \
    case "${VERSION_ID}" in \
      24.04) ver="1.1.0-2ubuntu0.1"; sha=70b188a86d81f30d7510aab30e25d638ed5037dded6691af1533952b71ac61de ;; \
      26.04) ver="1.2.0-3ubuntu0.1"; sha=bedeef1cf3268f90338c411cdb0a45b224d0660fd2240f310f380316c8244606 ;; \
      *) echo "no pinned brotli for ${VERSION_ID}" && exit 1 ;; \
    esac && \
    deb="libbrotli1_${ver}_amd64.deb" && \
    cur="$(dpkg-query -W -f='${Version}' libbrotli1 2>/dev/null || echo 0)" && \
    if dpkg --compare-versions "$cur" lt "$ver"; then \
      curl -fsSL --retry 5 --proto '=https' --tlsv1.2 -o "/tmp/${deb}" \
        "https://launchpad.net/ubuntu/+archive/primary/+files/${deb}" && \
      echo "${sha}  /tmp/${deb}" | sha256sum -c - && \
      dpkg -i "/tmp/${deb}" && rm "/tmp/${deb}"; \
    fi

# Same stale-snapshot problem for apt (CVE-2026-109518, HIGH), fixed in the
# security pocket on 2026-11-04. apt, libapt-pkg and apt-utils pin each other's
# exact version, so they are installed together; apt-utils only when the parent
# image ships it (the NGC base does). Checksummed, and only when newer.
# debs is split on purpose: it is a list of file paths.
# hadolint ignore=SC2086
RUN . /etc/os-release && \
    case "${VERSION_ID}" in \
      24.04) ver="2.8.4ubuntu0.1"; lib="libapt-pkg6.0t64"; \
             sha_apt=ad2ea7f107f250ba88b0bfdba31812a341e3247589647aa2b03b9dc4e8abf8ed; \
             sha_lib=a50f3e68a793f90b05f44a4b5f2f59f3ec7687e39b5d8bbd1da44c84671fa3d6; \
             sha_utils=244d4203093e4e47c40e7810bdecaace97501998487fc5fcd6c0a5fab6d223a3 ;; \
      26.04) ver="3.2.1ubuntu0.1"; lib="libapt-pkg7.0"; \
             sha_apt=0de729b8fe0e1c67c04e8e8d5bd6e0420dbd47f75b93f0b71c8e740edc2d5ffc; \
             sha_lib=94e5d41303265b66af0f8c70ade18bfb77260ad286edee6c8045faddef82b94c; \
             sha_utils=b84558a96657c2c6e9f612f4ac4d4da46536003cca06d3f9120037419b414176 ;; \
      *) echo "no pinned apt for ${VERSION_ID}" && exit 1 ;; \
    esac && \
    cur="$(dpkg-query -W -f='${Version}' apt 2>/dev/null || echo 0)" && \
    if dpkg --compare-versions "$cur" lt "$ver"; then \
      pkgs="apt:${sha_apt} ${lib}:${sha_lib}" && \
      if dpkg-query -W -f='${Status}' apt-utils 2>/dev/null | grep -q '^install ok installed$'; then \
        pkgs="${pkgs} apt-utils:${sha_utils}"; \
      fi && \
      debs="" && \
      for p in ${pkgs}; do \
        deb="${p%%:*}_${ver}_amd64.deb" && \
        curl -fsSL --retry 5 --proto '=https' --tlsv1.2 -o "/tmp/${deb}" \
          "https://launchpad.net/ubuntu/+archive/primary/+files/${deb}" && \
        echo "${p#*:}  /tmp/${deb}" | sha256sum -c - && \
        debs="${debs} /tmp/${deb}" || exit 1; \
      done && \
      dpkg -i ${debs} && rm -f ${debs}; \
    fi && \
    dpkg-query -W -f='${Package} ${Version}\n' apt "${lib}"

# Same stale-snapshot problem for nginx (CVE-2026-113425, CVE-2026-123007,
# CVE-2026-123633, CVE-2026-123634, HIGH; fixed in 1.24.0-2ubuntu7.20 on 24.04).
# nginx pins nginx-common to its exact version, so both go in together.
# Checksummed, and only when newer.
# debs is split on purpose: it is a list of file paths.
# hadolint ignore=SC2086
RUN . /etc/os-release && \
    case "${VERSION_ID}" in \
      24.04) ver="1.24.0-2ubuntu7.21"; \
             sha_nginx=c125a2ad6bfd25b6fdf92e3534a3facbf35180e05a054dcb84f68b63fc38227e; \
             sha_common=4176112bca331776560304ced6f6e6ca36fee2818a834d6ccdf79c6c58ed5e28 ;; \
      26.04) ver="1.28.3-2ubuntu1.14"; \
             sha_nginx=05a780d312e408d09482a8d735383a29b40514606f2855db94cd81da15f406d1; \
             sha_common=e9e6f64696bd5d0c74f06c3a5d95ac22746ee1a4ab1de62b616393a94db9b8ab ;; \
      *) echo "no pinned nginx for ${VERSION_ID}" && exit 1 ;; \
    esac && \
    cur="$(dpkg-query -W -f='${Version}' nginx 2>/dev/null || echo 0)" && \
    if dpkg --compare-versions "$cur" lt "$ver"; then \
      debs="" && \
      for p in "nginx_${ver}_amd64.deb:${sha_nginx}" "nginx-common_${ver}_all.deb:${sha_common}"; do \
        deb="${p%%:*}" && \
        curl -fsSL --retry 5 --proto '=https' --tlsv1.2 -o "/tmp/${deb}" \
          "https://launchpad.net/ubuntu/+archive/primary/+files/${deb}" && \
        echo "${p#*:}  /tmp/${deb}" | sha256sum -c - && \
        debs="${debs} /tmp/${deb}" || exit 1; \
      done && \
      dpkg -i ${debs} && rm -f ${debs}; \
    fi && \
    dpkg-query -W -f='${Package} ${Version}\n' nginx nginx-common

# glibc (CVE-2026-136270) and dbus (CVE-2026-143951), HIGH: the cached upgrade
# layer and the CUDA snapshot both lag the security pocket. Upgrade every
# installed binary of the two source packages (they pin each other's exact
# version) from the live archive, then fail on anything below the floor.
# hadolint ignore=SC2046
RUN . /etc/os-release && \
    case "${VERSION_ID}" in \
      24.04) floors="glibc=2.39-0ubuntu8.13 dbus=1.14.10-4ubuntu4.2" ;; \
      26.04) floors="glibc=2.43-2ubuntu2.8 dbus=1.16.2-2ubuntu4.1" ;; \
      *) echo "no glibc/dbus floor for ${VERSION_ID}" && exit 1 ;; \
    esac && \
    installed() { dpkg-query -W -f='${db:Status-Abbrev} ${binary:Package} ${source:Package} ${Version}\n' | \
      awk '$1 == "ii" && ($3 == "glibc" || $3 == "dbus") {print $2, $3, $4}'; } && \
    printf 'deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg snapshot=no] %s %s main universe\n' \
      http://archive.ubuntu.com/ubuntu "${VERSION_CODENAME}" \
      http://archive.ubuntu.com/ubuntu "${VERSION_CODENAME}-updates" \
      http://security.ubuntu.com/ubuntu "${VERSION_CODENAME}-security" > /tmp/fixes.list && \
    apt_fix=(-o Dir::Etc::SourceList=/tmp/fixes.list -o Dir::Etc::SourceParts=-) && \
    apt-get "${apt_fix[@]}" update && \
    apt-get "${apt_fix[@]}" install --yes --only-upgrade --no-install-recommends \
      $(installed | awk '{print $1}') && \
    rm -rf /tmp/fixes.list /var/lib/apt/lists/* && \
    while read -r pkg src cur; do \
      for f in ${floors}; do \
        if [ "${f%%=*}" = "$src" ] && ! dpkg --compare-versions "$cur" ge "${f#*=}"; then \
          echo "$pkg $cur < ${f#*=}"; exit 1; \
        fi; \
      done; \
    done < <(installed)

# Install SchedMD Slurm from the .deb packages built in the slurm-builder stage
# (replaces Ubuntu's stock slurm-wlm). We install via apt (not raw dpkg) so the
# runtime dependencies (libmunge2, libmariadb, ...) resolve automatically, as
# recommended by https://slurm.schedmd.com/quickstart_admin.html. munge is
# listed explicitly: the SchedMD packages only depend on libmunge2, not the
# munge daemon and user that slurm-init.sh needs.
# The slurm user/group get Debian's fixed UID/GID 64030, unless the parent
# image already defines them (the NGC and ROCm bases ship a slurm group).
COPY --from=slurm-builder /slurm-debs /tmp/slurm-debs
RUN apt-get update --yes && \
    apt-get install --yes --no-install-recommends \
        munge \
        /tmp/slurm-debs/slurm-smd_*.deb \
        /tmp/slurm-debs/slurm-smd-client_*.deb \
        /tmp/slurm-debs/slurm-smd-slurmctld_*.deb \
        /tmp/slurm-debs/slurm-smd-slurmd_*.deb \
        /tmp/slurm-debs/slurm-smd-slurmdbd_*.deb && \
    { getent group slurm >/dev/null || groupadd --system --gid 64030 slurm; } && \
    { id -u slurm >/dev/null 2>&1 || useradd --system --uid 64030 --gid slurm \
        --home-dir /nonexistent --no-create-home --shell /usr/sbin/nologin slurm; } && \
    apt-get clean && \
    rm -rf /tmp/slurm-debs /var/lib/apt/lists/*

# Strip AWS EFA Nsight plugin — AWS-only hardware, not used on Runpod.
# Its nic_sampler Go binary ships old Go stdlib that triggers HIGH Trivy CVEs.
RUN find /opt/nvidia /usr/local/cuda* -type d -name 'efa_metrics' \
        -print -exec rm -rf {} + 2>/dev/null || true

# Canonical's service manager, dropped into the 26.04 image outside dpkg, so
# there is no package to purge or upgrade. start.sh is the CMD and nothing
# invokes it, but its Go stdlib carries HIGH findings with no fixed build in
# 26.04. Same removal as sandbox-ubuntu; a no-op on 24.04.
RUN rm -rf /usr/bin/pebble /var/lib/pebble

# Install Python 3.11-3.13. Whichever of them is the release's own system
# python3 comes from the Ubuntu archive (3.12 on 24.04; 26.04's system python3
# is 3.14, which is not in this list), the rest from deadsnakes. The PPA is
# added by hand, so the build needs no add-apt-repository; the key is checked
# against the fingerprint Launchpad publishes for ~deadsnakes/ppa.
ARG DEADSNAKES_FINGERPRINT=F23C5A6CF475977595C89F51BA6932366A755776
RUN [[ -n "$RP_SKIP_PYTHON" ]] && exit 0; \
    . /etc/os-release && \
    GNUPGHOME="$(mktemp -d)" && export GNUPGHOME && \
    curl -fsSL --proto '=https' --tlsv1.2 \
        "https://keyserver.ubuntu.com/pks/lookup?op=get&search=0x${DEADSNAKES_FINGERPRINT}" \
      | gpg --dearmor -o /usr/share/keyrings/deadsnakes.gpg && \
    gpg --show-keys --with-colons /usr/share/keyrings/deadsnakes.gpg \
      | grep -q "^fpr:::::::::${DEADSNAKES_FINGERPRINT}:" && \
    rm -rf "${GNUPGHOME}" && \
    echo "deb [signed-by=/usr/share/keyrings/deadsnakes.gpg] https://ppa.launchpadcontent.net/deadsnakes/ppa/ubuntu ${VERSION_CODENAME} main" \
      > /etc/apt/sources.list.d/deadsnakes.list && \
    apt-get -o Acquire::Retries=10 update --yes --error-on=any && \
    apt-get -o Acquire::Retries=10 install --yes --no-install-recommends \
        python3.11-dev python3.11-venv python3.11-distutils \
        python3.12-dev python3.12-venv \
        python3.13-dev python3.13-venv && \
    rm -rf /var/lib/apt/lists/*;

# apt's python3-* modules land in /usr/lib/python3/dist-packages, built for the
# system python3 only, but every Debian-built interpreter has that dir on
# sys.path. Hide it from the non-system ones so a later `apt install python3-*`
# can't shadow or break pip packages for them (e.g. the default 3.12 on 26.04).
# Every installed interpreter is covered (one /etc/python3.X each), so adding a
# version needs no change here. No system python3 means nothing to skip.
RUN [[ -n "$RP_SKIP_PYTHON" ]] && exit 0; \
    sys_ver="$(/usr/bin/python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)" && \
    for d in /etc/python3.*/; do \
      v="${d#/etc/python}"; v="${v%/}"; \
      [[ "$v" == "$sys_ver" ]] && continue; \
      printf '%s\n' \
        'import sys' \
        'sys.path[:] = [p for p in sys.path if p != "/usr/lib/python3/dist-packages"]' \
        >> "/etc/python${v}/sitecustomize.py" || exit 1; \
    done;

# Install pip via verified get-pip.py
ARG GET_PIP_COMMIT=03f582d4710047617da50bd36a871b596e651363 # 26.3
ARG GET_PIP_SHA256=f7654c5589318e1d0789575b2586ce76937eb9943602adda8b15b3be3aa0dac3
RUN [[ -n "$RP_SKIP_PYTHON" ]] && exit 0; \
    curl -fsSL --proto '=https' --tlsv1.2 -o /tmp/get-pip.py \
        "https://raw.githubusercontent.com/pypa/get-pip/${GET_PIP_COMMIT}/public/get-pip.py" && \
    echo "${GET_PIP_SHA256}  /tmp/get-pip.py" | sha256sum -c - && \
    python3.11 /tmp/get-pip.py && \
    python3.12 /tmp/get-pip.py && \
    python3.13 /tmp/get-pip.py && \
    rm /tmp/get-pip.py

# Install virtualenv
RUN [[ -n "$RP_SKIP_PYTHON" ]] && exit 0; \
    for py in python3.11 python3.12 python3.13; do \
      "$py" -m pip install --upgrade --no-cache-dir \
        "pip==26.2.0" "virtualenv==21.14.13" "filelock==4.2.1" || exit 1; \
    done;

# Symlink default python/pip. python3 too: on 26.04 the system one is 3.14.
RUN [[ -n "$RP_SKIP_PYTHON" ]] && exit 0; \
    ln -sf /usr/bin/python3.12 /usr/local/bin/python && \
    ln -sf /usr/bin/python3.12 /usr/local/bin/python3 && \
    ln -sf /usr/local/bin/pip3.12 /usr/local/bin/pip && \
    ln -sf /usr/local/bin/pip3.12 /usr/local/bin/pip3;

COPY --from=ghcr.io/astral-sh/uv:0.13.4@sha256:9f130421e930bfbdc563c00740466603f8723158e90297d07957c2294640262b /uv /uvx /bin/

# Drop any pip-installed uv from the base image (e.g. NGC ships an old one in
# /usr/local/bin that shadows our pinned /bin/uv and trips Grype).
RUN pip uninstall -y uv 2>/dev/null || true

COPY --from=requirements requirements.txt /requirements.txt
COPY --from=scrub_stale_metadata scrub-stale-metadata.py /tmp/scrub-stale-metadata.py

# Install Jupyter and hf_transfer packages
RUN python -m pip install --upgrade --no-cache-dir -r requirements.txt && \
    python /tmp/scrub-stale-metadata.py /requirements.txt && \
    rm /tmp/scrub-stale-metadata.py

# NGINX Proxy
COPY --from=proxy nginx.conf /etc/nginx/nginx.conf
COPY --from=proxy snippets /etc/nginx/snippets
COPY --from=proxy readme.html /usr/share/nginx/html/readme.html

# Copy the README.md
COPY README.md /usr/share/nginx/html/README.md

# Start Script
COPY --from=scripts --chmod=755 start.sh /

# Keeps the parent image's own entrypoint in the chain under tini.
COPY --from=scripts --chmod=755 nvidia-init.sh /opt/runpod/nvidia-init

# Welcome Message
COPY --from=logo runpod.txt /etc/runpod.txt
RUN cat >> /root/.bashrc <<'EOF'
cat /etc/runpod.txt
cat <<'BANNER'

For detailed documentation and guides, please visit:
https://docs.runpod.io/
and https://blog.runpod.io

BANNER
EOF

# Platform scripts in the pod run their own tini; without this they warn three
# lines into the pod log. The ENTRYPOINT below passes -s regardless.
ENV TINI_SUBREAPER=1

# -s: a Runpod Pod does not start the image's entrypoint as PID 1, and without
# it tini reaps nothing. nvidia-init then runs the CUDA/NGC parent entrypoint
# when the parent has one, and the CMD below in either case.
ENTRYPOINT ["/usr/bin/tini", "-s", "-g", "--", "/opt/runpod/nvidia-init"]
CMD ["/start.sh"]
