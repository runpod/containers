# pytorch-cluster

A cluster variant of the Runpod PyTorch image for **multi-node GPU clusters**.
It layers two things on top of `runpod/pytorch`:

1. **RDMA / InfiniBand user-space stack** — `libibverbs1`, `ibverbs-providers`,
   `rdma-core`, `ibverbs-utils`, `infiniband-diags`, `perftest`.
2. **A self-contained monitoring stack**, managed by `supervisord`:
   - **node_exporter** (`:9100`) and **dcgm-exporter** (`:9400`) run on **every** node.
     Exception: on a **MIG slice** dcgm-exporter is not started — embedded DCGM
     can't initialise inside a MIG instance without `CAP_SYS_ADMIN` — so that
     node has no GPU metrics.
   - **Prometheus** (`127.0.0.1:9090`) and **Grafana** (public `:8889` via the auth proxy) run **only on `node-0`**.

Published to its own repository, with the pytorch tag scheme, e.g.
`runpod/pytorch-cluster:<version>-cu1281-torch280-ubuntu2404`. Its version
series is its own, so it need not match the `runpod/pytorch` it builds on.

**Default image:** `runpod/pytorch-cluster:<version>-cu1300-torch2150-ubuntu2404`
(PyTorch 2.15, CUDA 13 driver 580+). PyTorch 2.15 makes the rewritten NCCL
backend the default for `init_process_group("nccl")`, and it adds the NIXL
backend of `torch.distributed._transport` for one-sided transfers, for example
KV-cache movement in disaggregated inference. The base `runpod/pytorch` 2.15
image ships the `nixl` package, and the RDMA stack here lets its bundled UCX
use InfiniBand/RoCE. See [../pytorch/README.md](../pytorch/README.md#recommended-image-pytorch-215)
for the NCCL migration notes (`nccl-legacy`, `TORCH_DIST_USE_NCCL2=0`).

## How it works at startup

The image reuses the shared `/start.sh`, which invokes the `/post_start.sh` hook
shipped here. On start, `post_start.sh`:

1. On the head (**`NODE_RANK=0`**), renders `/etc/prometheus/prometheus.yml` with a
   `node` (`:9100`) and `dcgm` (`:9400`) scrape target for **every peer found in
   `/etc/hosts` whose name starts with `node-`** (falls back to localhost).
2. Starts `supervisord`, which brings up the exporters on every node.
3. On the head (`NODE_RANK=0`), starts Prometheus + Grafana via `supervisorctl`.

Grafana is pre-provisioned with a Prometheus datasource pointing at
`http://127.0.0.1:9090`, so the query traffic never leaves the head node.

## Pre-baked dashboards

Grafana auto-loads these dashboards (at the top level — no nested folder) from
`/var/lib/grafana/dashboards`. The branded **Runpod Cluster Home** is set as the
default landing page (replacing Grafana's welcome page):

- **Runpod Cluster Home** — branded landing: hero stats + quick links to the rest.
- **GPU Fleet Overview** — cluster-wide utilization, Tensor Core activity, power,
  memory, temperature and XID error count.
- **GPU Training Deep Dive** — per-node/per-GPU compute saturation (GPU / SM /
  Tensor), precision-pipe (FP16/32/64) and DRAM activity, framebuffer memory,
  clocks, PCIe/NVLink throughput, and XID/ECC/replay errors.
- **Node & System** — CPU, memory, disk I/O, network, filesystem, load (from
  node_exporter).
- **Fabric & Interconnect** — InfiniBand RX/TX, NVLink & PCIe throughput, and
  PCIe replay rate.

The training signals (Tensor Core / DRAM / NVLink activity) come from DCGM
profiling (DCP) metrics, so dcgm-exporter runs with Runpod's extended counter
set at `/etc/dcgm-exporter/extended-counters.csv` (from the `runpod/ansible-host`
monitoring role) rather than the default. Note this set uses
`DCGM_FI_PROF_GR_ENGINE_ACTIVE` (compute-engine active ratio) as the utilization
signal instead of the coarse `DCGM_FI_DEV_GPU_UTIL`.

> **Upgrading from an image with dcgm-exporter 4.8.1 or older:** the exporter
> (4.8.3+) renamed the per-node label on DCGM metrics from `Hostname` to
> `hostname`. The pre-baked dashboards are updated, but your own Grafana panels,
> alerts or recording rules that use `Hostname` (e.g. `{Hostname="node-0"}`,
> `by (Hostname)`, `{{Hostname}}`) return nothing until you switch them to
> `hostname`.

> **Upgrading from an image with dcgm-exporter 4.8.x or older:** dcgm-exporter
> 4.9+ refuses to load bitmask fields, so `DCGM_FI_DEV_CLOCKS_EVENT_REASONS` is
> no longer exported. It is replaced by `DCGM_EXP_CLOCK_EVENTS_COUNT`, a gauge
> with one series per reason (`clock_event` label: `power_cap`, `sw_thermal`,
> `hw_thermal`, `hw_slowdown`, `hw_power_brake`, `gpu_idle`, …) counting the
> samples in the last 5 minutes that had it set. Panels, alerts or recording
> rules on the old metric return nothing until you rewrite them, e.g.
> `DCGM_FI_DEV_CLOCKS_EVENT_REASONS != 0` becomes
> `DCGM_EXP_CLOCK_EVENTS_COUNT{clock_event=~"power_cap|hw_slowdown|sw_thermal|hw_thermal|hw_power_brake"} > 0`.
> Leave out `gpu_idle`: the old bitmask counted an idle GPU as throttled.

Inspect running services with `supervisorctl status`; logs live under
`/var/log/supervisor/`.

## Accessing Grafana

Grafana is reached on port `8889` (expose it on the `node-0` pod). The auth proxy
fronts Grafana there; Grafana itself binds loopback `:3300`. Auto-login is
handled by a tiny reverse proxy that mirrors Jupyter's shared-token model.

### Seamless auto-login — shared token (mirrors Jupyter)

Jupyter takes a shared secret from `$JUPYTER_PASSWORD` and the console opens
`…-8888.proxy.runpod.net/lab?token=<JUPYTER_PASSWORD>`. Grafana **reuses the same
`JUPYTER_PASSWORD` secret**:

- Grafana binds loopback `:3300` with `[auth.proxy]`; a tiny stdlib proxy
  (`config/grafana-proxy/auth_proxy.py`) listens on `:8889`.
- The proxy reads `?token=` (or its `cluster_auth` cookie), constant-time
  compares it to `JUPYTER_PASSWORD`, and on match proxies to Grafana injecting
  `X-WEBAUTH-User` + setting an HttpOnly cookie so the browser SPA stays logged
  in. No/invalid token → no header → Grafana login form.
- Client-supplied `X-WEBAUTH-*` is stripped (unspoofable), and Grafana is
  loopback-only so nothing bypasses the proxy.

Setup (nothing new — same secret as Jupyter):
1. The pod already has **`JUPYTER_PASSWORD`** (the Jupyter secret). Omit it → no
   auto-login, Grafana shows its login form. Set `GRAFANA_PASSWORD` only if you
   want a Grafana-specific token instead. `GRAFANA_CLUSTER_TOKEN` is a second
   token the proxy also accepts (`ray-cluster` sets it to the Ray cluster token).
2. The console opens `https://<pod>-8889.<proxy-base>/?token=<JUPYTER_PASSWORD>`.

Notes:
- **Dev pods:** set `RUNPOD_PROXY_BASE=dev-proxy.runpod.net` so `post_start.sh`
  builds the correct `root_url` (defaults to `proxy.runpod.net`). Only
  `proxy.runpod.net` and `dev-proxy.runpod.net` are accepted; any other value
  (or a pod id that isn't lowercase letters and digits) leaves `root_url` unset.
- The logged-in user is `GRAFANA_PROXY_USER` (default `runpod`, Admin via
  `auto_assign_org_role`).
- `GRAFANA_UPSTREAM` (default `127.0.0.1:3300`) must be `127.0.0.1` or
  `localhost`: the proxy forwards `?token=` upstream, so any other host falls
  back to the default with a warning.
- **No admin/admin login.** The username/password login form and HTTP basic auth
  are disabled, and the built-in admin account gets a random password at startup
  — the auth proxy is the only way in.
- **`JUPYTER_DISABLE_AUTH` does not apply here.** It turns off JupyterLab's own
  token only; the Grafana proxy still compares `?token=` against
  `JUPYTER_PASSWORD` (or `GRAFANA_PASSWORD`). With the password unset the proxy
  fails closed and Grafana shows its login form.

## Building locally

The cluster image builds `FROM` a published `runpod/pytorch:*` tag, so that base image
must exist first (build it, or point `BASE_IMAGE` at a published tag). Then:

```bash
./bake.sh pytorch-cluster cu1281   # or another per-CUDA-major group
```
