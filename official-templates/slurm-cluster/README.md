# Runpod Slurm Cluster

`runpod/slurm-cluster` is the supported image for Slurm Instant Clusters. It layers on `runpod/pytorch-cluster`, so CUDA, PyTorch, RDMA, monitoring, Jupyter and SSH are already installed, along with pinned SchedMD Slurm and munge packages. Controller and compute nodes use the same image and therefore the same Slurm version.

The image owns startup. Its entrypoint prepares munge, starts `munged`, `slurmctld` on the controller and `slurmd` on every node under supervisord, then hands off to the container command through tini. It installs nothing at boot; all setup and launch code is contained in the image.

## Runpod interface

The image carries `com.runpod.slurm-cluster=true` and `ENTRYPOINT ["/opt/runpod/slurm/entrypoint"]`. Images built `FROM` it inherit both; keep that entrypoint and override only `CMD`.

Runpod supplies only values the image cannot know:

| Input | Owner | Purpose |
|---|---|---|
| `NODE_ROLE=SLURM_CONTROLLER` or `SLURM_COMPUTE` | Runpod | Selects `slurmctld`; `slurmd` runs in both roles |
| `RUNPOD_CLUSTER_ID` | Runpod | Legacy munge-key derivation only when no cluster secret was supplied |
| `/run/runpod/slurm/munge.key` | Runpod, optional | Random 32–1024-byte cluster secret, mounted read-only; preferred for all new clusters |
| `RUNPOD_SLURM_NODES` | Runpod | Fixed Slurm hostlist, such as `node-[0-3]`, including every rank for the cluster's lifetime |
| `RUNPOD_SLURM_CPUS`, `RUNPOD_SLURM_SOCKETS`, `RUNPOD_SLURM_CORES_PER_SOCKET`, `RUNPOD_SLURM_THREADS_PER_CORE` | Runpod | CPU topology |
| `RUNPOD_SLURM_REAL_MEMORY_MIB` | Runpod | Memory available to jobs, less the node reserve |
| `RUNPOD_SLURM_CGROUP_V2` | Runpod | `1` when the node can contain jobs with cgroup v2, else `0` |
| `RUNPOD_GPU_COUNT` | Runpod | GPU count; the entrypoint renders GRES config |
| `/etc/hosts`, `/etc/nccl.conf`, rank/address/NIC env | Runpod | Cluster membership and fabric topology |

The image's static `slurm.conf` owns ports, plugins, timers, logging, scheduler and state locations. `slurmctld` listens on 6817 and `slurmd` on 6818. At boot the entrypoint validates the fixed topology env and renders `runpod.conf`, `cgroup.conf` and `gres.conf` inside the container; no external Slurm config files are mounted. Cluster size and rank inventory are fixed for the cluster's lifecycle, so no running-pod topology reconciliation is needed.

With no `NODE_ROLE`, the entrypoint starts no Slurm processes and simply runs the CMD, so the image also works for local development. A role with neither a mounted secret nor `RUNPOD_CLUSTER_ID`, a malformed secret, malformed or inconsistent topology, or an unknown role fails the boot rather than forming a partially configured cluster.

## Extending the image

```dockerfile
FROM runpod/slurm-cluster:1.0.0-cu1300-torch2150-ubuntu2404
RUN python -m pip install --no-cache-dir axolotl
CMD ["/start.sh"]
```

Pin application dependencies in the derived image. Do not upgrade Slurm or munge independently on one node, and do not replace the entrypoint; Runpod rejects an image whose capability label is not `true` or whose entrypoint it does not support.

`tests/interface.sh <image-ref>` checks the label and entrypoint, invalid-input failures, and a real two-node CPU Slurm cluster using only the Runpod-provided env and mounted secret.
