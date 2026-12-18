# runpod/slurm-cluster: the supported Slurm Instant Cluster image.
# The base already pins SchedMD Slurm, munge, supervisord and tini. This layer
# adds static configuration and the launch entrypoint. Runpod supplies fixed
# topology env and the munge key; the entrypoint renders dynamic config at boot.
ARG BASE_IMAGE=non-existing
FROM ${BASE_IMAGE}

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

COPY config/slurm/slurm.conf /etc/slurm/slurm.conf
COPY config/slurm/cgroup.conf /etc/slurm/cgroup.conf
COPY config/slurm/gres.conf /etc/slurm/gres.conf
COPY config/slurm/runpod.conf /etc/slurm/runpod.conf
COPY config/supervisor/slurm.conf /etc/supervisor/conf.d/slurm.conf
COPY --chmod=755 slurm/entrypoint.sh /opt/runpod/slurm/entrypoint

# Debian's Slurm tools also look in /etc/slurm-llnl. Keep the compatibility
# links in the image rather than creating them on every boot.
RUN mkdir -p /etc/slurm-llnl /var/spool/slurmctld /var/spool/slurmd \
        /var/log/slurm /var/log/munge /var/lib/munge /run/munge && \
    ln -sf /etc/slurm/slurm.conf /etc/slurm-llnl/slurm.conf && \
    ln -sf /etc/slurm/gres.conf /etc/slurm-llnl/gres.conf

# Keep in sync with the SchedMD packages built by official-templates/base.
# A derived image that changes Slurm gets a warning at boot: all members must
# run compatible versions, and the interface test runs against the pin.
ENV SLURM_CLUSTER_SLURM_VERSION=26.05.2

# 6817: slurmctld (controller only). 6818: slurmd (every node).
EXPOSE 6817 6818

LABEL com.runpod.template.variant="slurm-cluster" \
      com.runpod.slurm-cluster="true"

ENTRYPOINT ["/opt/runpod/slurm/entrypoint"]
CMD ["/start.sh"]
