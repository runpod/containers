# The `-cluster` variant: a thin layer on top of runpod/pytorch that adds the
# RDMA/InfiniBand user-space stack plus a self-contained monitoring stack
# (DCGM + node_exporter on every node; Prometheus + Grafana on node-0).
#
# BASE_IMAGE is a published runpod/pytorch tag (see docker-bake.hcl).

ARG BASE_IMAGE=non-existing

ARG DCGM_VERSION=4.6.1
ARG DCGM_APT_VERSION=1:${DCGM_VERSION}-1
ARG DCGM_EXPORTER_VERSION=4.8.4

# dcgm-exporter binary source. We lift only the exporter binary + default
# counter CSVs from NVIDIA's pinned image; the DCGM runtime it links against
# (libdcgm) is installed via apt below.
# Since 4.8.2 NVIDIA only publishes the distroless flavour; its binary only
# needs glibc (verified to run on ubuntu22.04's glibc 2.35).
# ⚠️ If bumping the tag, re-verify /usr/bin/dcgm-exporter and /etc/dcgm-exporter,
# and check the release notes for label/metric renames: the dashboards key off
# the `hostname` and `gpu` labels (exporter 4.8.3 renamed `Hostname` -> `hostname`).
ARG DCGM_EXPORTER_IMAGE=nvcr.io/nvidia/k8s/dcgm-exporter:${DCGM_VERSION}-${DCGM_EXPORTER_VERSION}-distroless
FROM ${DCGM_EXPORTER_IMAGE} AS dcgm-exporter-src

FROM ${BASE_IMAGE}

SHELL ["/bin/bash", "-o", "pipefail", "-c"]
ENV DEBIAN_FRONTEND=noninteractive

# DCGM runtime package. `datacenter-gpu-manager-4` is a virtual package; apt
# needs the concrete CUDA-major provider (datacenter-gpu-manager-4-cuda12 for
# CUDA 12.x bases, -cuda13 for CUDA 13.x). docker-bake.hcl sets this per matrix
# entry; the default matches the CUDA 12.x targets. -core (libdcgm) is pinned
# explicitly as well: the provider depends on `-core (= <same version>)`, but
# apt resolves -core to the newest version and fails rather than step it down.
ARG DCGM_APT_VERSION
ARG DCGM_PACKAGE=datacenter-gpu-manager-4-cuda12

# RDMA/InfiniBand user-space stack, supervisor (process manager for the
# monitoring daemons), and the DCGM runtime (provides libdcgm for the
# embedded dcgm-exporter). The NVIDIA CUDA apt repo is already configured in
# the base image.
# libpmix2t64: base ships SchedMD Slurm, whose mpi/pmix plugin dlopens
# libpmix.so.2 at runtime, so nothing depends on it. Without it slurmctld and
# slurmd log "can not load PMIx library" and `srun --mpi=pmix` fails. It lives
# here, not in base, because only cluster images run Slurm, and adding it to
# base (with libhwloc-plugins, libxnvctrl0) broke autoresearch cuda1290's
# torch.compile with CUBLAS_STATUS_INVALID_VALUE.
RUN apt-get update --yes && \
    apt-get install --yes --no-install-recommends \
        libibverbs1 ibverbs-providers rdma-core ibverbs-utils infiniband-diags perftest \
        supervisor \
        libpmix2t64 \
        linux-tools-generic \
        "${DCGM_PACKAGE}=${DCGM_APT_VERSION}" \
        "datacenter-gpu-manager-4-core=${DCGM_APT_VERSION}" && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

# GDRCopy user-space library (libgdrapi) and gdrcopy_* tools, built from source:
# NVIDIA's apt packages depend on nvidia-dkms-kernel and would pull a driver
# build stack into the image. The gdrdrv kernel module is the host's: without
# /dev/gdrdrv, gdr_open() fails and NCCL/NVSHMEM run without GDRCopy.
# `exes_install` also adds generic copybw/sanity/... symlinks; drop those.
ARG GDRCOPY_VERSION=2.7
ARG GDRCOPY_SHA256=806d6d3a3dabb966cb699ca6f9f035ab333a43ac8c24838f8589f0ad6b1ceae9
RUN curl -fsSL --proto '=https' --tlsv1.2 -o /tmp/gdrcopy.tar.gz \
        "https://github.com/NVIDIA/gdrcopy/archive/refs/tags/v${GDRCOPY_VERSION}.tar.gz" && \
    echo "${GDRCOPY_SHA256}  /tmp/gdrcopy.tar.gz" | sha256sum -c - && \
    tar -xzf /tmp/gdrcopy.tar.gz -C /tmp && \
    make -C "/tmp/gdrcopy-${GDRCOPY_VERSION}" -j"$(nproc)" \
        prefix=/usr/local CUDA=/usr/local/cuda lib_install exes_install && \
    rm -f /usr/local/bin/copybw /usr/local/bin/copylat /usr/local/bin/apiperf /usr/local/bin/sanity && \
    ldconfig && \
    rm -rf /tmp/gdrcopy* && \
    ldconfig -p | grep 'libgdrapi.so.2 ' && \
    command -v gdrcopy_copybw gdrcopy_sanity

# perf (linux-tools-generic above). Ubuntu's /usr/bin/perf wrapper only runs
# the build for the running kernel (`uname -r`, the host's), which a container
# never matches, so put the packaged binary first on PATH. The perf_event_open
# ABI is backward compatible across kernels; profiling still needs the host's
# perf_event_paranoid and the container's seccomp/capabilities to allow it.
RUN perf_bin=$(find /usr/lib/linux-tools -path '*-generic/perf' | sort -V | tail -n 1) && \
    [[ -x "$perf_bin" ]] && \
    ln -sf "$perf_bin" /usr/local/bin/perf && \
    perf --version

# node_exporter — system metrics (pinned + SHA-256 verified).
ARG NODE_EXPORTER_VERSION=1.13.1
ARG NODE_EXPORTER_SHA256=5c00c5234f1ee45900b25539a5a0ab82146a098c15c16a4ec3bc855b597a6477
RUN curl -fsSL --proto '=https' --tlsv1.2 -o /tmp/node_exporter.tar.gz \
        "https://github.com/prometheus/node_exporter/releases/download/v${NODE_EXPORTER_VERSION}/node_exporter-${NODE_EXPORTER_VERSION}.linux-amd64.tar.gz" && \
    echo "${NODE_EXPORTER_SHA256}  /tmp/node_exporter.tar.gz" | sha256sum -c - && \
    tar -xzf /tmp/node_exporter.tar.gz -C /tmp && \
    mv "/tmp/node_exporter-${NODE_EXPORTER_VERSION}.linux-amd64/node_exporter" /usr/local/bin/node_exporter && \
    chmod +x /usr/local/bin/node_exporter && \
    rm -rf /tmp/node_exporter*

# Prometheus — scraper + query engine (pinned + SHA-256 verified).
ARG PROMETHEUS_VERSION=3.16.0
ARG PROMETHEUS_SHA256=68727009472a2c02e1ff7f062fd5b3e637285bffc8fc2d340c76fb449d6e0f34
RUN curl -fsSL --proto '=https' --tlsv1.2 -o /tmp/prometheus.tar.gz \
        "https://github.com/prometheus/prometheus/releases/download/v${PROMETHEUS_VERSION}/prometheus-${PROMETHEUS_VERSION}.linux-amd64.tar.gz" && \
    echo "${PROMETHEUS_SHA256}  /tmp/prometheus.tar.gz" | sha256sum -c - && \
    tar -xzf /tmp/prometheus.tar.gz -C /tmp && \
    mv "/tmp/prometheus-${PROMETHEUS_VERSION}.linux-amd64/prometheus" /usr/local/bin/prometheus && \
    mv "/tmp/prometheus-${PROMETHEUS_VERSION}.linux-amd64/promtool" /usr/local/bin/promtool && \
    chmod +x /usr/local/bin/prometheus /usr/local/bin/promtool && \
    rm -rf /tmp/prometheus*

# Grafana OSS — dashboards (pinned + SHA-256 verified).
ARG GRAFANA_VERSION=13.3.2
ARG GRAFANA_BUILD=44555861735
ARG GRAFANA_SHA256=e6f06cf4ad96a4809294c2e78d3ebe6bc42a79bff36ffe35eefbe502fc19aa87
RUN curl -fsSL --proto '=https' --tlsv1.2 -o /tmp/grafana.tar.gz \
        "https://dl.grafana.com/grafana/release/${GRAFANA_VERSION}/grafana_${GRAFANA_VERSION}_${GRAFANA_BUILD}_linux_amd64.tar.gz" && \
    echo "${GRAFANA_SHA256}  /tmp/grafana.tar.gz" | sha256sum -c - && \
    mkdir -p /usr/share/grafana && \
    tar -xzf /tmp/grafana.tar.gz -C /usr/share/grafana --strip-components=1 && \
    ln -sf /usr/share/grafana/bin/grafana /usr/local/bin/grafana && \
    rm -f /tmp/grafana.tar.gz

# dcgm-exporter — GPU metrics (embedded DCGM mode; links libdcgm from apt).
COPY --from=dcgm-exporter-src /usr/bin/dcgm-exporter /usr/local/bin/dcgm-exporter
COPY --from=dcgm-exporter-src /etc/dcgm-exporter /etc/dcgm-exporter
# Runpod extended counter set (DCP profiling + reliability fields used by the
# dashboards). Sourced from runpod/ansible-host monitoring role.
COPY config/dcgm/extended-counters.csv /etc/dcgm-exporter/extended-counters.csv

# Monitoring config + supervisor programs + the start hook.
COPY config/supervisor/cluster.conf /etc/supervisor/conf.d/cluster.conf
COPY config/grafana.ini /etc/grafana/grafana.ini
COPY config/provisioning /etc/grafana/provisioning
# Tiny shared-token front proxy for Grafana (mirrors Jupyter's token model and
# reuses the same JUPYTER_PASSWORD secret, passed in the URL as ?token=). Pure
# stdlib — no extra deps. It checks the token and injects the auth.proxy header.
COPY config/grafana-proxy/auth_proxy.py /opt/grafana-proxy/auth_proxy.py
# Pre-baked Grafana dashboards (loaded by the provisioning provider above).
COPY config/dashboards /var/lib/grafana/dashboards
COPY --chmod=755 post_start.sh /post_start.sh

RUN mkdir -p /etc/prometheus /var/lib/prometheus \
             /var/lib/grafana /var/log/grafana /var/log/supervisor

# Exposed service: the Grafana UI is served on 8889 (via the auth proxy). The
# Runpod template for this variant must map 8889/HTTP named "Grafana".
# (Inherited from pytorch/base: 8888 Jupyter, 22 SSH.)
EXPOSE 8889
LABEL com.runpod.template.variant="pytorch-cluster" \
      com.runpod.ports.8889="Grafana (HTTP)"

# CMD ["/start.sh"] is inherited from the base image; /start.sh runs
# /post_start.sh, which is where the cluster monitoring is brought up.
