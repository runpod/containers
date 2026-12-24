# Smoke tests for Runpod container images

Spins up each image on a real Runpod pod, waits for it to stay healthy
for `DWELL_SEC` seconds, runs image-appropriate CUDA, HTTP, and optional
ComfyUI functional checks, then terminates the pod. Designed to catch the failure modes that **only
appear on a real GPU host** and that local `docker run` would miss:
driver-version mismatches, broken NCCL/NVRTC, missing CUDA libs,
`start.sh` regressions, JupyterLab proxy misconfiguration, etc.

```
./test_images.py [path/to/images.yaml] [group_filter]
```

The code is split into a small package next to the entry point:

```
tests/
├── README.md               ← you are here
├── test_images.py          ← entry point: main() + summary + CLI
├── reap_clusters.py        ← deletes leaked smoke-test Instant Clusters (prod, dev)
├── comfyui/                ← ComfyUI functional-test models and workflow
├── unit/                   ← unittest suite for the logic below (no network)
└── runpod_smoke/
    ├── config.py           ← env vars, sentinels, shared mutable state
    ├── log.py              ← thread-tagged logging
    ├── manifest.py         ← parser + value normalizers
    ├── api.py              ← REST API v2 + GraphQL client: auth, requests, error classification
    ├── instances.py        ← GPU/CPU catalog, budget resolution, exclude filter, CUDA axis
    ├── pod.py              ← pod create/lifecycle/signals, registry auth
    ├── checks.py           ← SSH/proxy checks, CUDA functional check, REST API v2 log diagnostics
    ├── comfyui.py          ← ComfyUI proxy, model, workflow, and PNG checks
    ├── runner.py           ← test_pair / test_image (per-image orchestration)
    ├── cluster.py          ← Instant Cluster create/members/delete (GraphQL), signal-safe cleanup
    ├── cluster_checks.py   ← pytorch-cluster checks: node identity, monitoring stack, Grafana
    ├── cluster_runner.py   ← test_cluster_pair (one cluster per attempt)
    └── cluster_report.py   ← per-cluster check x node table (log, SUMMARY, step summary)
```


## Prerequisites

1. **Python ≥ 3.9** (stdlib only — no pip install needed).
2. **A Runpod API key** with **pod-management** permissions, in either
   `RUNPOD_API_KEY` or `~/.runpod/config.toml` as `apikey = '...'`:

   ```bash
   export RUNPOD_API_KEY=<YOUR_RUNPOD_API_KEY>
   ```

   Generate one at <https://www.runpod.io/console/user/settings>. There is
   no CLI dependency — everything goes through REST API v2 (see
   `runpod_smoke/api.py`). The key is validated at startup with
   `GET /v2/account/ssh-keys`; a bad key fails fast before any pod is
   created.

3. **SSH key registered on your Runpod account.** `test_images.py`
   probes every pod over SSH for the real readiness signal and the
   GPU/CUDA functional check. Register the public half at
   <https://www.runpod.io/console/user/settings#ssh-keys> and keep the
   private half at one of `~/.runpod/ssh/runpodctl-ssh-key`,
   `~/.ssh/runpodctl-ssh-key`, or point `RUNPOD_SSH_KEY` at it.

   The private key file must be mode `600` — OpenSSH refuses
   group/world-readable keys, and the SSH probe will fail every pod
   with no obvious reason.

4. **(Recommended)** A Docker Hub registry credential on the account,
   named with `REGISTRY_AUTH_NAME` (or pinned by `REGISTRY_AUTH_ID`).
   Runpod datacenters share an anonymous Hub IP pool that hits the
   `toomanyrequests` rate limit fast — without auth, parallel runs in
   particular produce a wave of "image pull backoff" failures that look
   like image bugs but aren't.

   Nothing is picked implicitly. Unset means anonymous pulls; a name the
   account doesn't have stops the run before the first pod. Handing a
   pod the wrong login is worse than handing it none — Docker Hub
   answers `unauthorized: incorrect username or password` and never
   falls back to an anonymous pull, so even a public image fails.


## Quick start

Smallest possible manifest — single CPU image:

```yaml
# images-quickstart.yaml
base_cpu:
    images:
    - runpod/base:1.0.6-dev-ubuntu2404
```

Run it:

```bash
./test_images.py images-quickstart.yaml
```

You should see, in order:

1. `loaded N GPU types from GET /v2/catalog/gpus` — startup catalog query
2. `using registry auth: …` — the named credential resolved (or `no
   registry auth requested` when none was asked for)
3. `==================== running 1 job(s) with MAX_PARALLEL=1 ===`
4. `attempt: CPU pod …` → `pod p-xxx created, waiting for RUNNING`
5. `t+Ns endpoint=root@…:NNNN ssh_probe=OK` — pod is up
6. `dwelling 60s and re-probing SSH...`
7. `--- pod metadata for p-xxx ---` + log dump
8. `Cleaning up pod p-xxx...`
9. `===== SUMMARY ===== totals: 1 PASS, 0 FAIL, 0 UNVERIFIED, 0 SKIP`

Exit code is `0` if no `FAIL` and no `SKIP`, `1` otherwise. `SKIP` is
treated as a failure by default because it means no real validation
happened; set `ON_SKIP=warn` (CI: `on-skip: 'warn'`) to keep the job
green with a yellow GitHub Actions warning annotation, or `ON_SKIP=pass`
for the legacy fully-lenient behaviour. See the [Outcomes](#outcomes)
table below.

To test a single group from a larger manifest:

```bash
./test_images.py images.yaml base_cpu
```


## Test lifecycle

For every `(image, instance)` pair the manifest produces, the script
runs this sequence and reports the outcome as soon as one step fails.

| # | Step | Failure → |
|---|------|---|
| 1 | `POST /v2/pods` with `gpu.id` (or an auto-picked `cpu.id` + `vcpuCount`), `disk`, `ports`, `startSsh`, registry credential, and either `gpu.minCudaVersion` or `gpu.allowedCudaVersions`. Transient failures (429, 5xx, transport) are retried up to `CREATE_RETRIES` with linear backoff. | `UNAVAILABLE` (no capacity — try next instance) / `CREATE_FAIL` (bad image tag, auth, malformed request — any non-capacity, non-transient error after retries) |
| 2 | Poll `GET /v2/pods/{id}` until a one-shot `ssh <user>@host -p port 'echo ready'` succeeds against **either** `ssh.direct` or `ssh.proxy` — see [SSH endpoints](#ssh-endpoints). SSH is the only readiness signal. `status` is **not** one: Runpod reports `RUNNING` from the moment the pod is scheduled, while the image may still be downloading for another ten minutes, so it is read only for the terminal `EXITED`/`ERROR`/`TERMINATED` values, which stop the poll immediately. | `FAIL` on a terminal status, on a container-init rejection, or on a container-start failure in the logs; `STUCK` if no endpoint was ever offered or the container had not started yet; `UNVERIFIED` only if the container was demonstrably logging and still nothing answered |
| 3 | **CUDA functional check** over SSH — see [Functional check](#functional-check). Image-driven: pytorch ref → `torch.cuda` + matmul + torchvision/torchaudio GPU ops; cuda/rocm ref → `nvidia-smi` + `nvcc`; neither → skip | `FAIL` (image is broken — stop iterating; another GPU won't help) |
| 4 | **Image hygiene checks** (each opt-in) — `pip check`, `virtualenv`, `uv`, system CA store, certifi bundle, in that order. See [Hygiene checks](#hygiene-checks) | `FAIL` (named per check — a conflicting pin, a CA upgrade that did nothing, a shadowing uv) |
| 5 | **JupyterLab proxy-first check** (only when `test_jupyter: true`) — checks the public proxy; SSH probes `/api/status` only to diagnose a proxy failure | `FAIL` (Jupyter did not start, or is not exposed as `8888/http`) |
| 6 | **Generic proxy-first port checks** (optional `test_ports`) — each service must return HTTP 200 through `https://<pod-id>-<port>.proxy.runpod.net/`; SSH diagnoses failures | `FAIL` (service unavailable or incorrectly exposed) |
| 7 | **ComfyUI proxy-first reachability** (only when `test_comfyui: true`) — public `:8188` first, sending the pod's `COMFYUI_PASSWORD`; SSH diagnoses a failed proxy check. Then, through the proxy, `POST /prompt`, `GET /` and `GET /system_stats` without the password, and with a wrong one, must all return `401`. Then FileBrowser on public `:8080`: `GET /api/resources` without a session and an `admin` login with a wrong password or `adminadmin12` must return `401`, and a login with `FILEBROWSER_PASSWORD` must return `200` and a session that lists `/workspace` | `FAIL` (ComfyUI unavailable, incorrectly exposed, or answering without its password; FileBrowser open without a session or not taking `FILEBROWSER_PASSWORD`) |
| 8 | **ComfyUI functional generation** (only when `test_comfyui_functional: true`) — provision models via RunpodDirect, execute the workflow, then validate a real PNG through the public proxy | `FAIL` (model, workflow, node, GPU, or output failure) |
| 9 | **ComfyUI-Manager install** (only when `test_comfyui_manager: true`) — install the node in `manager_node.json` via the Manager, reboot ComfyUI, then verify its class imports via `/object_info` and that torch is unchanged in `/system_stats` | `FAIL` (install, reboot, dep resolution, or the install replacing torch) |
| 10 | **REST API v2 container-log scan** — backfill stdout and scan it for configured error/crash markers | `FAIL` on a matching marker or an unverified empty API response |
| 11 | Sleep `DWELL_SEC`, re-probe SSH (catches "boots fine then crashes after 30s") | `FAIL` if SSH stops responding |
| 12 | Re-probe ComfyUI `/system_stats` after dwell, then re-scan REST API v2 logs | `FAIL` if ComfyUI died during dwell, or logs contain a new error marker |
| 13 | `dump_pod_logs` — API container logs, API system-log error markers, and GPU SMI over SSH | _(diagnostic only)_ |
| 14 | `DELETE /v2/pods/{id}` (always — even on Ctrl-C / exception via `atexit` + signal handlers). A 404 counts as success. | _(diagnostic only)_ |

`test_image()` then iterates over the next instance candidate when the
result was `UNAVAILABLE`, `STUCK` or `UNVERIFIED`, and short-circuits on
`PASS`, `FAIL`, or `CREATE_FAIL`. With `check_all_gpu: true`, each resolved GPU is
instead run as an independent job, so the summary shows compatibility across
the full selected GPU set. Adding `cuda_versions:` splits it further — one
job per (GPU, CUDA version) — see [CUDA axis](#cuda-axis).


## SSH endpoints

`GET /v2/pods/{id}` returns two ways in, and the harness tries both:

| | `ssh.direct` | `ssh.proxy` |
|---|---|---|
| target | the container's sshd, straight over TCP | `ssh.runpod.io`, relayed |
| login | `root` | an opaque routing token from `username` |
| needs | Runpod to allocate a public port for `22/tcp` | only a machine assignment |
| supports | everything | interactive shell and remote commands only — no SCP, SFTP or port forwarding |

**Runpod does not always allocate the direct port**, and when it does it
can be late — one measured pod was proxy-only at t+601s and got its port at
t+700s. A pod that never gets one shows only "SSH" in the console, with no
"SSH over exposed TCP" block, and `ssh.direct` stays null. Both cases are
why the poll accepts either endpoint and always waits out `CREATE_TIMEOUT`
rather than deciding early that a proxy-only pod is hopeless.

Direct is tried first (one fewer hop), the proxy on the same poll if direct
is absent or refuses. Whichever answers is reused by every later check, so a
pod validated through the proxy runs the same CUDA, Jupyter, port and
ComfyUI checks — none of them need SCP or port forwarding. The readiness
line names the endpoint and its kind, so the log shows which path was used.

The proxy invocation comes from `ssh.proxy.command` rather than being
assembled by hand, plus the `-i` and `-o StrictHostKeyChecking=no` that the
field's own description says to add, plus `-tt`: the proxy rejects a
connection with `Your SSH client doesn't support PTY` when no terminal is
allocated, and a single `-t` declines to allocate one because the harness's
stdin is not a terminal. Output is stripped of the `\r` a PTY introduces so
it parses the same as a direct connection.

**Who is blamed for a timeout comes from the two log streams, not from
which endpoints existed.** `status` is useless for this — it reads `RUNNING`
from scheduling time onward — so the verdict is read from evidence, worst
first:

| evidence | verdict |
|---|---|
| system log has no `create/start container` yet | still pulling → `STUCK` |
| container log announced sshd | Runpod's path is broken → `STUCK` |
| container log empty | not started → `STUCK` |
| container started, no sshd line | ambiguous → `UNVERIFIED` |
| neither stream readable | could not look → `UNVERIFIED` |

Both streams are scanned for a container-start failure before any of this,
and the **unfiltered** system log is what gets scanned. `SYS_LOG_ERROR_PATTERN`
narrows that stream for display only — it matches error/fail/crash wording, so
markers like `exec: "/start.sh": no such file or directory` never reach
`sys_errors`. Classifying from the filtered subset silently downgraded a
broken entrypoint to a capacity gap.

The system log is checked first because it is authoritative on the one
question the container's log cannot answer — whether Runpod has finished
downloading the image at all. It narrates the hand-off in plain text:

```
<layer> Extracting [====>]  1.2MB/13.3MB
<layer> Pull complete
Status: Downloaded newer image for runpod/comfyui:1.4.6-cuda12.8
create container runpod/comfyui:1.4.6-cuda12.8
start container for runpod/comfyui:1.4.6-cuda12.8: begin
```

The second row is the one that matters most in practice: a pod whose log
ends in `Start script(s) finished, Pod is ready to use.` did everything
asked of it, and reporting that as a problem with the image turns a
platform hiccup into a failed release.

**Endpoints are passed by value, never looked up by address.** Every pod's
proxy answers at the same `ssh.runpod.io:22` and is distinguished only by
the routing token in `username`, so anything keyed on `(host, port)` is one
global slot that parallel pods overwrite. The endpoint that answered
readiness is carried through every later check as a value, because a
wrong-token connection does not fail — it lands on a different live pod and
returns a plausible result for it.


## Outcomes

The summary at the end of every run groups results into four buckets.
The granular per-pod outcomes below collapse into them:

| summary | per-pod outcome | what it means | what to do |
|---|---|---|---|
| `PASS` | `PASS` | Image booted, all checks passed, survived dwell. | nothing |
| `FAIL` | `FAIL` | Pod was created and the container itself proved broken (CUDA check failed, JupyterLab didn't start, crashed during dwell, etc.). Moving to another GPU won't help — the image is the problem. | fix the image |
| `FAIL` | `CREATE_FAIL` | Pod-create returned a non-capacity, non-transient orchestrator error (bad image tag, registry auth, malformed request, missing CUDA version). | fix the manifest / image ref / auth |
| `FAIL` | `FAIL` (container init) | `nvidia-container-cli` rejected the container in the prestart hook — typically the image's `NVIDIA_REQUIRE_CUDA` floor is above the host driver, e.g. a `cu1290` image pinned to CUDA 12.4. Deterministic, so no other instance type is tried. | pin a CUDA version the image supports, or fix the image's requirement |
| `FAIL` | `FAIL` (container start) | The container never started: unexecutable or missing entrypoint, wrong architecture, an OCI runtime refusal, or an OOM kill before sshd. Read from **both** log streams before a readiness timeout is attributed to the host — a container that was never created has no stdout of its own, so an OCI refusal appears only in Runpod's system log. From the outside it is indistinguishable from a slow host. | fix the image |
| `UNVERIFIED` | any `UNVERIFIED` | The container was writing to its log but **never announced sshd**, and nothing answered within `CREATE_TIMEOUT` — with no init rejection or start failure. A wedged host and an entrypoint that never got as far as starting SSH cannot be told apart from here, so neither is claimed. Also used when the log API itself was unreachable, i.e. we could not look, and on an Instant Cluster whose head cannot scrape its own exporters on its cluster address (network timeout) while they answer on `127.0.0.1`: the platform's cluster network is broken, not the image. | re-run; if it repeats on every host, suspect the image's `start.sh` |
| `SKIP` | all `UNAVAILABLE` | Runpod had no capacity on **any** candidate instance type. | retry later, expand `instances:` list, or raise `max_price_per_hour` |
| `SKIP` | some `STUCK` + rest `UNAVAILABLE` | At least one instance was scheduled but the evidence pointed away from the image: no SSH endpoint was ever offered, the container had not emitted a single log line (still pulling), or **the container's own log said sshd was up and nothing reached it anyway** — Runpod never provided a working path. | retry later — usually transient; if a large image times out every run, raise `create-timeout` |

`FAIL` always exits `1`. `UNVERIFIED` also exits `1`, except under
`ON_SKIP=pass` — only the catalog sweep sets that, and it knowingly accepts
many flaky hosts per run, while every release gate uses `warn` or `fail`
where an unverified image must not ship. `UNVERIFIED` is counted and printed
in its own bucket regardless, so it is never mistaken for a capacity gap.

Before `ON_SKIP` gets a say, `SKIP` and `UNVERIFIED` jobs are **retried
automatically**: once every job has run, the ones that ended SKIP or
UNVERIFIED (and only those) are run again, up to `SKIP_RETRIES` rounds (CI:
`skip-retries`, default `5`), waiting `SKIP_RETRY_DELAY × round` seconds first
(CI: `skip-retry-delay`, default `300` → 5, 10, 15, 20, 25 min). This takes the place
of the manual "Re-run failed jobs" click when capacity is tight. `FAIL` is
never retried. A retry that comes back SKIP does not downgrade an earlier
`UNVERIFIED`. Retries are off under `ON_SKIP=pass`.

`SKIP` is governed by `ON_SKIP` (env-var) / `on-skip` (CI input), one of:

* `fail` (default) — exit `1` + `::error::` annotation. Job goes red.
* `warn`           — exit `0` + `::warning::` annotation. Job stays
  green; the run shows a yellow warning bubble in the PR check tab.
* `pass`           — exit `0`, no annotation (legacy lenient mode).

Unknown values silently coerce to `fail` so a typo never disables the
safer default. The summary lists the **instance that produced the outcome** in brackets,
so you can tell whether a `FAIL` correlates with a specific GPU type:

```
================================== SUMMARY =================================
totals: 3 PASS, 1 FAIL, 1 SKIP

  FAIL   runpod/pytorch:…cu1300-torch260… [RTX 5090] -- CUDA/GPU functional check failed
  SKIP   runpod/rocm:…rocm644-ubuntu2404… -- no capacity on any of 1 candidate instance type(s)
  PASS   runpod/base:…ubuntu2404 [CPU]
  PASS   runpod/base:…cuda1281-ubuntu2404 [RTX A5000]
  PASS   runpod/base:…cuda1300-ubuntu2404 [RTX 4090]
```


## Common invocations

```bash
# Default manifest path is ./images, group filter is none.
./test_images.py

# Explicit manifest path
./test_images.py /path/to/my-images.yaml

# Only one group from a multi-group manifest
./test_images.py images.yaml pytorch

# Run 3 images in parallel (caps live pods at 3)
MAX_PARALLEL=3 ./test_images.py images.yaml

# Skip the 60s post-boot dwell to get faster iterations during debugging
DWELL_SEC=0 ./test_images.py images.yaml base_cpu

# Use a non-default SSH key
RUNPOD_SSH_KEY=~/.ssh/my_runpod_key ./test_images.py images.yaml

# Attach a registry credential by name (unset = anonymous pulls)
REGISTRY_AUTH_NAME='dockerhub-prod' ./test_images.py images.yaml
# …or by id
REGISTRY_AUTH_ID='clxxxxxxxxxx' ./test_images.py images.yaml

# Keep the job green on SKIP but surface a yellow warning (GitHub
# Actions warning annotation in the PR check tab).
ON_SKIP=warn ./test_images.py images.yaml

# Fully lenient — script exits 0 on SKIP with no annotation.
ON_SKIP=pass ./test_images.py images.yaml

# Run the checked-in ComfyUI end-to-end example. This downloads the configured
# model and can take several minutes.
python3 ./tests/test_images.py ./tests/comfyui/images.example.yaml comfyui
```

If a pod gets stuck (rare), `Ctrl-C` cleans up — `SIGINT`/`SIGTERM` are
trapped and trigger `cleanup_all()`, which deletes every pod the script
created.

For pods the script misses, the real safety net is CI-side: a
`cancel-in-progress` PR cancel can SIGKILL the runner before
`cleanup_all()` finishes, so the `.github/workflows/reap-pods.yml` cron
sweeps any `smoketest-*` pod older than ~60 min and deletes it. It reads
each pod's age from its name, so it never touches a human's pod.

> **There is no server-side auto-terminate.** The old CLI accepted
> `--terminate-after <RFC3339>`; REST API v2 has no equivalent field, so
> `reap-pods.yml` is now the *only* backstop against a leaked pod billing
> indefinitely. Keep that cron healthy.


## Manifest schema

```yaml
groupname:
    images:                # list of docker images to test (required)
    - imagename
    instances:             # explicit list of GPU display names, priority order
    - "RTX A4000"
    max_price_per_hour: 1.0   # OR budget filter — auto-pick cheapest first
    min_vram_gb: 16           # extra filter for budget mode
    manufacturer: Nvidia      # 'Nvidia' or 'AMD' filter for budget mode
    exclude_instances:        # subtract fnmatch patterns from candidates
    - "*Blackwell*"
    min_cuda_version: "13.0"  # 'X.Y' string for --min-cuda-version (fallback only)
    check_all_gpu: true       # test every matching GPU independently
    test_jupyter: true        # opt-in JupyterLab in-pod + proxy check
    test_ports:               # optional generic HTTP services
    - 8080                    # probes `/`; use `8080/health` to hit a path
    test_pip_check: true      # `pip check` must be clean
    pip_check_allow:          # ...except these inherited conflicts
    - "datasets 4.4.1 has requirement fsspec"
    test_ca_certs: true       # no revoked root in the system trust store
    min_ca_certs_version: 20260816   # ...and the patched package arrived
    test_python_tls: true     # ...nor in the certifi bundle
    python_tls_venv: /path/to/venv/bin/activate   # if the app owns a venv
    revoked_ca_names:         # overrides the default list in checks.py
    - emSign
    test_uv: true             # exactly one uv, and it resolves
    test_virtualenv: true     # virtualenv works on every python3.X
    test_dcgm_exporter: true  # dcgm-exporter serves the dashboard labels
    test_python_path: true    # only the system python3 sees apt's modules
```

Field reference:

| field | description |
|---|---|
| `images` | Docker images to test. **Required.** |
| `instances` | Explicit list of GPU display names, tried in order as a **fallback chain** — the group gets one pod per image, on the first candidate with capacity. One pod per GPU is `check_all_gpu`, not this. One of `instances:` or `max_price_per_hour:` is required (except for `base_cpu`). |
| `max_price_per_hour` | USD/hr budget — auto-pick any GPU at this price or below, cheapest first. Loses to explicit `instances:` if both are set. |
| `min_vram_gb` | Extra filter for budget mode (default 0). |
| `manufacturer` | `Nvidia` or `AMD` filter for budget mode (default: any). |
| `exclude_instances` | fnmatch-style patterns (case-insensitive) subtracted from the candidate list AFTER `instances:` or budget selection. Useful for blocking known-bad host pairings without rewriting the whole list. Patterns match **display** names, not catalog ids, so Blackwell needs `B200*`, `B300*`, `RTX 5090`, `RTX PRO *`, `PRO 6000 MIG *` — `"*Blackwell*"` matches nothing, and a bare `B300` misses `B300 MIG 34GB`. A block applies to the whole group; to block a GPU for only some images, generate the manifest with `--exclude-instance-for 'REF_GLOB: PATTERN, ...'` (action input `exclude-instances-for`), which moves the matching refs into their own group. |
| `min_cuda_version` | `X.Y` floor sent as `gpu.minCudaVersion`. Used as a **fallback** when the image tag doesn't encode a CUDA version (e.g. an opaque upstream tag like `25.11`); tags like `cu1281` / `cuda1281` / `cuda13.0` are parsed and win. Superseded by `cuda_versions` — the API rejects both fields on one request. |
| `cuda_versions` | `all`, `allowed`, or a list of exact `X.Y` versions. Turns on the [CUDA axis](#cuda-axis): each candidate GPU is tested once per version, pinned with `gpu.allowedCudaVersions`. `allowed` is `all` minus versions below the image's floor (tag marker, else `min_cuda_version`, which `allowed` keeps for that purpose). Default: unset (no axis). |
| `check_all_gpu` | `true` / `false` — use every catalog GPU matching `min_vram_gb` and `manufacturer`, with one independent result row per `(image, GPU)`. Mutually exclusive with budget selection in generated manifests and potentially expensive. Default: `false`. |
| `test_jupyter` | `true` / `false` — when true, the pod is created with `JUPYTER_PASSWORD=admin` in env and HTTP port 8888 exposed, then the script SSHes in and verifies JupyterLab is actually listening. Use for groups whose images use `container-template/start.sh` (`runpod/base`, `runpod/pytorch`, `runpod/autoresearch`, `rocm`). Skip for images with their own entrypoint. Default: `false`. |
| `test_torch_packages` | `true` / `false` — extends the CUDA check with a torchvision `nms` and a torchaudio `resample` on the GPU, plus a torchcodec WAV round trip on torch 2.9+ (the version from which the images ship it). All three become **required** where they are expected: an image in the group that doesn't have one fails. Use for `runpod/pytorch` and its `-cluster` layer; skip for images that ship torch alone (`runpod/base` `-pytorch251` tags). Default: `false`. |
| `cluster` | `true` / `false` — run the group as an **Instant Cluster** instead of a pod. See [Instant Cluster tests](#instant-cluster-tests-pytorch-cluster). Refused unless `RUNPOD_ENV=dev` (or `ALLOW_PROD_CLUSTERS=1`). Implies `test_jupyter`; ignores `check_all_gpu` and `cuda_versions`. Default: `false`. |
| `cluster_nodes` | Pods per cluster, ≥ 1. Default: `2` (head + one worker — the smallest shape that exercises cross-node scraping). |
| `cluster_gpus_per_node` | GPUs per node. Must be a size the GPU type offers for clusters (`nodeGroupGpuSizes`); unset picks the smallest. |
| `cluster_types` | createCluster types to try, in order, for each GPU before moving to the next GPU: `TRAINING` (console: Standard cluster), `SLURM`, `APPLICATION`, `RAY`. Any refusal of one type moves on to the next. Default: `[TRAINING, SLURM]`; set it to the type the image is built for (`[SLURM, TRAINING]` for pytorch-cluster). |
| `test_ports` | Optional list of HTTP ports. Each is exposed as `<port>/http` and must return HTTP 200 through the Runpod public proxy. An entry may be `<port>/<path>` (e.g. `80/health`) to probe a specific route instead of `/`. On a proxy failure, the test probes `127.0.0.1:<port>` over SSH to distinguish a service startup failure from an exposure/configuration error. |
| `test_comfyui` | `true` / `false` — exposes `8188/http` and runs a labelled proxy-first ComfyUI reachability check. After dwell it verifies `/system_stats` again because the container can survive a ComfyUI crash. Default: `false`. |
| `test_comfyui_functional` | `true` / `false` — implies `test_comfyui`; downloads/verifies the configured model through ComfyUI-RunpodDirect, POSTs the workflow, waits for completion, then validates a non-empty PNG from `/view`. The ComfyUI workflow enables it for both PR and release runs. |
| `test_comfyui_manager` | `true` / `false` — implies `test_comfyui`; installs the custom node in `comfyui/manager_node.json` through ComfyUI-Manager (`/v2/manager/queue`), reboots ComfyUI (`/v2/manager/reboot`), then verifies the node's class is importable via `/object_info` **and** that `/system_stats` reports the same torch version and device types as before the install. The venv is `--system-site-packages`, so a dependency that pulls its own torch into the venv shadows the baked one while the node still imports; the fingerprint is what catches that. Needs a `comfyui_manager` (4.x) image: ComfyUI listens on loopback behind the password proxy, so Manager's loopback-gated installs are open and `security_level = normal` decides the rest. |
| `test_pip_check` | `true` / `false` — runs `pip check` in the pod and fails on any conflict not matched by `pip_check_allow`. Catches a bumped pin that no longer satisfies something already in the image, which a boot check cannot see. Default: `false`. |
| `pip_check_allow` | List of substrings of `pip check` output to accept instead of failing on, for conflicts inherited from a vendor base image. Keep each entry narrow (`datasets 4.4.1 has requirement fsspec`, not `datasets`) so a *new* conflict in the same package still fails. Matched as plain substrings, not patterns. |
| `test_ca_certs` | `true` / `false` — asserts no CA in `revoked_ca_names` is still trusted in the **system** store, and that HTTPS still validates against it. Shell-only, so it is safe for images with no Python. Worth enabling everywhere: `apt-get install --only-upgrade ca-certificates` exits 0 when the distro has not published the patched package yet, and this is what turns that silent non-fix into a red build. Default: `false`. |
| `min_ca_certs_version` | dpkg version floor for the installed `ca-certificates` package, e.g. `20260816`. This is the direct check: the images ship whatever distrust decision the distro published, so what we assert is that its patched package actually arrived. Without it an `--only-upgrade` that found nothing to upgrade exits 0 and the image looks patched when it is not. Requires `test_ca_certs`. |
| `test_python_tls` | `true` / `false` — the same assertion against the **certifi** bundle, which is the store `pip`, `requests` and ComfyUI use. Separate flag because upgrading the system store does not touch certifi, and not every image ships Python. Default: `false`. |
| `python_tls_venv` | Path to an `activate` script sourced before the certifi check, for images whose application runs in its own virtualenv rather than the system interpreter (ComfyUI). Default: system `python`. |
| `revoked_ca_names` | CA subject substrings that must not be trusted, matched case-insensitively against certificate subjects, so a family prefix (`emSign`) covers every root in it. Applies to both CA checks. Default: the list in `tests/runpod_smoke/checks.py` — extend that when a root is revoked, and use this field only for a one-off run. |
| `test_uv` | `true` / `false` — exactly one `uv` on `$PATH`, no pip-installed copy shadowing it, and a real `uv venv` + `uv pip install`. The duplicate test is the point: a parent image can ship a pip-installed uv that shadows the pinned binary, the Dockerfiles remove it, and this fails if a base image brings it back. Default: `false`. |
| `test_virtualenv` | `true` / `false` — creates a virtualenv with every `python3.X` the image ships. For `runpod/base`, which pins one virtualenv version across three interpreters: a pin that stops supporting the oldest fails only for whoever uses it. Default: `false`. |
| `test_dcgm_exporter` | `true` / `false` — scrapes the in-pod dcgm-exporter on `:9400` (retrying for up to ~2 minutes while DCGM starts) and requires `DCGM_FI_DEV_GPU_UTIL` and `DCGM_FI_DEV_FB_USED` with a non-empty `hostname` label, the series the Grafana dashboards build their Node dropdowns from. For `runpod/pytorch-cluster`, which runs the exporter on every pod. Default: `false`. |
| `test_ray` | `true` / `false` — starts a one-node Ray head in the pod, asserts Ray sees at least one GPU, runs a `num_gpus=1` task doing a torch CUDA matmul, checks `ray_` metrics on `:20217/metrics`, then stops Ray. For `runpod/ray-cluster`, whose own launch needs a multi-node cluster; multi-node formation is not exercised in CI. Default: `false`. |
| `test_burn` | `true` / `false` — for `runpod/burn`. Requires `vulkaninfo --summary` to list an NVIDIA device, runs the prebuilt `/opt/burn-starter` binary and requires both `cuda: OK` and `vulkan: OK` (the same matmul on each backend, compared with the CPU), and requires a `rust` kernel in `jupyter kernelspec list`. The binary runs directly rather than through `cargo run`, so a stale build fingerprint cannot turn the check into a rebuild. Default: `false`. |
| `test_blender` | `true` / `false` — for `runpod/blender`. Boots the pod with a test `BLENDER_MCP_TOKEN`. Requires the driver's `libnvoptix.so.1` to be mounted; in `blender -b`, requires Cycles to be set to OptiX on the GPU without the check setting it (the image's `runpod_gpu.py` must pick it) and EEVEE's renderer to name the NVIDIA GPU. Then calls the MCP endpoint on `:8000` with a Host that is not localhost, as the Runpod proxy sends: 401 without the token, a session with it, exactly the allowed tools, an image back from `look`, and `search_assets` on Poly Haven not switched off; `mcp.log` must not record tool-call arguments and `blender.log` must not start with the Wayland `XDG_RUNTIME_DIR` error. Then calls the Serverless handler in-process: a scripted Cycles job (two frames on OptiX), an EEVEE job and an uploaded `.blend` saved for EEVEE (a job without an engine keeps it), each frame at the requested size and not blank, and requires an empty job to be refused. Last, runs `start.sh` with `BLENDER_MODE=serverless` and one job through the SDK's `--test_input`, which must complete. Default: `false`. |
| `test_python_path` | `true` / `false` — `/usr/lib/python3/dist-packages` (apt's `python3-*` modules) must be on `sys.path` for the system `/usr/bin/python3` and for no other `python3.X` in the image, and `python3` must resolve to the same version as `python`. Interpreters are enumerated, not listed. For `runpod/base`. Default: `false`. |

The `base_cpu` group is special: the manifest needs ONLY an `images:`
list for that group — no `instances:` / `max_price_per_hour:` /
`min_vram_gb:`. The flavor is chosen from `GET /v2/catalog/cpus` by
`instances.pick_cpu_flavor()` — cheapest per-vCPU flavor whose range
admits `CPU_VCPU_COUNT`, preferring better-reported availability. Pin one
with `CPU_FLAVOR_ID` if you need a specific tier.

The functional workflow and model manifest live under `tests/comfyui/`.
Set `COMFYUI_SAVE_DIR` to retain the validated PNG locally; the composite
action uploads it when `save-comfyui-images: "true"`.


## CUDA axis

`--min-cuda-version` / `gpu.minCudaVersion` is only a **floor**: the
scheduler may place the pod on any host at or above it. In practice that
means a `cu1281` image gets tested on whatever driver Runpod happens to
have free — observed values for the same GPU have ranged from 12.8 to
13.2 across two runs an hour apart. So a plain `PASS` says "works
somewhere", not "works on 12.8".

`cuda_versions:` fixes that by pinning `gpu.allowedCudaVersions`, which
the API matches **exactly**:

```yaml
base_gpu:
    images:
    - runpod/pytorch:1.2.0-cu1281-torch2121-ubuntu2404
    check_all_gpu: true
    manufacturer: Nvidia
    min_vram_gb: 16
    cuda_versions: all        # or: a list of exact versions
```

```yaml
    cuda_versions:
    - "12.8"
    - "13.0"
```

Two expansion modes, depending on `check_all_gpu`:

| | one job per | short-circuit |
|---|---|---|
| `cuda_versions` + `check_all_gpu: true` | **(GPU, version)** — the full matrix | no |
| `cuda_versions` alone | **version**, candidates = GPUs offering it | yes, first PASS wins |

The second mode exists so that adding an axis to a budget-filtered group
doesn't silently turn one pod into a product of ~20 cards × N versions.

`cuda_versions: allowed` is `all` limited to the versions the image can
actually be scheduled on: at or above the tag's CUDA marker (`cu1290` →
12.9 and up), or `min_cuda_version` for tags without one. A GPU whose free
versions are all below that floor is recorded as SKIP with that reason.
The release sweep (`.github/workflows/gpu-sweep-release.yml`) uses it.

`instances:` together with `check_all_gpu: true` is a matrix over exactly
those GPUs — one job each — rather than a fallback chain. The CI generator
refuses the combination to keep its inputs unambiguous; hand-written or
sweep manifests may use it.

**Only pairings the catalog reports capacity for are attempted.**
`GET /v2/catalog/gpus?include=AVAILABILITY&product=POD` returns, per GPU,
`cudaVersions: [{version, available}]`. Because matching is exact, pinning
a version nobody reports yields a capacity error rather than a fallback —
so unavailable pairings are dropped at planning time instead of burning a
pod each. A GPU with no usable version is recorded as a SKIP row and
appears in the matrix as a full row of `·`.

**`cudaVersions` is scoped to one cloud tier.** The catalog is fetched with
`cloud=$CLOUD_TYPE` (default `SECURE`), and a GPU with no host in that tier
comes back with an empty version list — 16 of 47 catalog GPUs are
community-only, including every GeForce card and both V100s. Pods are
created in the same tier, so those GPUs are genuinely untestable in that
run, and the SKIP note names the tier rather than claiming the API reports
nothing. The tiers do not nest (`A40`, `L4`, `H100 SXM`, `B200` and `B300`
have no community hosts), so covering the whole catalog needs both.

`CLOUD_TYPE` therefore takes a list, or `ALL`, and one invocation sweeps
each tier:

```sh
CLOUD_TYPE=ALL ON_SKIP=pass python3 tests/test_images.py <manifest> <group>
```

[`gpu-compat.example.yaml`](gpu-compat.example.yaml) is a ready full-catalog
sweep in this shape — every GPU, every CUDA version it reports capacity for.

Planning happens once per tier, since availability, CUDA versions and
prices are all scoped to one; the resulting jobs then share a single worker
pool, and each job carries its tier through to `POST /v2/pods`. Practical
consequences:

* `MAX_CUDA_COMBOS` caps the **combined** job count, so a two-tier sweep
  can't silently double the pod count.
* The summary labels every row with its tier, and the step summary emits
  one GPU × CUDA pivot per tier — the same (GPU, CUDA) pairing can be
  tested in both, and one grid would drop one of the two outcomes.
* CPU groups are planned only once. Their candidate labels already encode a
  tier each (see `CPU_CANDIDATES`), so they ignore this axis.

`MAX_CUDA_COMBOS` (default 120) caps the fan-out; jobs past the cap are
dropped with a warning.

The axis is NVIDIA-only — AMD cards report no `cudaVersions`, and turning
it on for a ROCm sweep produces zero jobs plus a `::warning::` saying so.

### Result matrix

With an axis active, the job's step summary gains a pivot table on top of
the flat list:

```
### GPU x CUDA

| GPU               | CUDA 12.4 | CUDA 12.8 | CUDA 13.0 | CUDA 13.2 |
|-------------------|-----------|-----------|-----------|-----------|
| A100 SXM          | ✅        | ✅        | ✅        | ·         |
| B200              | ·         | ·         | ✅        | ·         |
| PRO 6000 MIG 48GB | ·         | ·         | ✅        | ✅        |
| RTX A6000         | ·         | ✅        | ⚠️        | ·         |
| Tesla V100        | ·         | ·         | ·         | ·         |

✅ pass · ❌ fail · ⚠️ skip (pod attempted, no capacity) · · not attempted
```

`⚠️` and `·` are different events: yellow means a pod was created for that
exact pairing and Runpod had no capacity; a dot means the pairing never
reached a create because the catalog said so up front.

Both the table and the flat list are always written to
`$GITHUB_STEP_SUMMARY`, which is readable on the run page without
permission to download job logs. Set `SMOKE_RESULTS_JSON` (the composite
action does, behind `upload-results-json`) to also emit a machine-readable
report for diffing runs:

```json
{
  "generated_at": "2026-08-31T10:03:03Z",
  "totals": { "PASS": 28, "FAIL": 0, "SKIP": 25 },
  "results": [
    { "image": "…", "status": "PASS", "instance": "A40",
      "cuda": "13.0", "requested_cuda": "13.0", "note": "" }
  ]
}
```

`cuda` is what the host reported (`Pod.cudaVersion`); `requested_cuda` is
what we pinned. They differ only if the API ever stops honouring the pin,
which is worth knowing.


## Example manifest (the real one used in this repo)

Lives outside the repo at `~/tmp/runpod-scripts/testing/images` — the
manifest is environment-specific (image tags depend on which branch
you're testing). Annotated example covering every supported pattern:

```yaml
# CPU-only base image — no instances:, no budget, just images.
base_cpu:
    images:
    - runpod/base:1.0.6-dev-ubuntu2404
    - runpod/base:1.0.6-dev-ubuntu2604
    test_jupyter: true              # base CPU image still ships JupyterLab

# GPU base image, budget-selected. The CUDA functional check is auto-
# applied because the tag contains 'cuda1281' / 'cuda1290' / 'cuda1300'.
base_gpu:
    images:
    - runpod/base:1.0.6-dev-cuda1281-ubuntu2404
    - runpod/base:1.0.6-dev-cuda1300-ubuntu2404
    max_price_per_hour: 1.0
    min_vram_gb: 16
    manufacturer: Nvidia
    test_jupyter: true

# autoresearch — torch lives in /opt/autoresearch/.venv, NOT importable
# from system python. The image-driven check picks nvidia-smi (because
# tag has 'cuda' but no 'pytorch' / 'torch\d' marker), which is what
# we want — we'd never get a clean torch import over SSH otherwise.
autoresearch:
    images:
    - runpod/autoresearch:1.0.6-dev-cuda1281-ubuntu2404
    max_price_per_hour: 1.0
    min_vram_gb: 16
    manufacturer: Nvidia
    test_jupyter: true

# AMD ROCm — explicit instance list because only MI300X carries ROCm.
rocm:
    images:
    - runpod/rocm:1.0.6-dev-rocm644-ubuntu2404-py312-pytorch260
    - runpod/rocm:1.0.6-dev-rocm644-ubuntu2404-py312-pytorch271
    instances:
    - MI300X
    test_jupyter: true

# runpod/pytorch — torch in system python, full torch.cuda check runs.
# PyTorch ≤ 2.6 wheels ship kernels only for sm_50…sm_90; Blackwell GPUs
# are sm_100/sm_120, so booting on one of them gives "no kernel image
# is available for execution on the device". Filter them out:
pytorch:
    images:
    - runpod/pytorch:1.0.6-dev-cu1281-torch260-ubuntu2404
    - runpod/pytorch:1.0.6-dev-cu1300-torch260-ubuntu2404
    max_price_per_hour: 1.0
    min_vram_gb: 16
    manufacturer: Nvidia
    test_jupyter: true
    test_torch_packages: true
    exclude_instances:
    - "*Blackwell*"
```


## Environment variables

| var | default | description |
|---|---|---|
| `RUNPOD_ENV` | `prod` | `prod` or `dev`. Selects the API (`api.runpod.io` / `api.runpod.dev`) and the pod proxy (`proxy.runpod.net` / `dev-proxy.runpod.net`). The API key and registered SSH key must belong to the same environment. |
| `RUNPOD_API_ORIGIN` / `RUNPOD_PROXY_DOMAIN` | per `RUNPOD_ENV` | Override either host directly. REST v2 is `<origin>/v2`, GraphQL `<origin>/graphql`. |
| `ALLOW_PROD_CLUSTERS` | `0` | `1` lets `cluster: true` groups run on prod. |
| `CLUSTER_EXCLUDE_DATA_CENTERS` | `K3S-POC` | csv of data centers a cluster must not land in; one that does is deleted at once and the GPU counts as no capacity. K3S-POC is a stopped dev host that placement still picks. |
| `LOG_ERROR_IGNORE` | first-boot slurmctld state-file lines, container cgroup lines, cross-node slurm.conf hash lines | Regex; container-log lines matching it are skipped by the error scan. The default only drops the "Could not open … state file" / "Trying backup state save file" lines a brand-new slurmctld always logs; the cgroup lines slurmd and slurmstepd log because the platform's slurm.conf enables cgroups in a cgroup v1 container ("Cannot find slurmd cpu/memory cgroup", "unable to open '/sys/fs/cgroup/…/tasks'", "cgroup namespace '…' not mounted"); slurmctld's "Node … appears to have a different slurm.conf", which the platform's per-node config rendering always produces; slurmctld's "Job accounting information gathered, but not stored", logged after every job because the platform's slurm.conf gathers accounting with no AccountingStorageType; and ComfyUI-Manager's "An error occurred while fetching 'https://api.comfy.org/nodes?…': Expecting value: line 1 column 1 (char 0)", a non-JSON page from the node registry during its background refresh. Every other Slurm error, PMIx included, still fails the scan. Empty disables. |
| `CLUSTER_TYPES` | `""` | csv overriding every group's `cluster_types`, e.g. `SLURM` to skip Standard entirely. |
| `CLUSTER_DATA_CENTER_IDS` | `""` | Optional csv pinning cluster placement (e.g. `MFS-1`). |
| `CLUSTER_DEPLOY_COST` | `0` | Per-node $/hr; `createCluster`'s `deployCost` is this × `cluster_nodes` (the API divides it by the pod count). `0` reads the current price (`lowestPrice` with `isCluster`, else `clusterPrice` × GPUs per node); the API rejects anything below its current minimum. |
| `CLUSTER_RECREATE_COOLDOWN` | `300` | Seconds `createCluster` waits after the run's last cluster delete. A cluster created seconds after another was deleted can get a cluster network where no node reaches `node-N` (Prometheus scrapes 0 nodes, slurmd can't register). `0` disables. |
| `CLUSTER_PODS_TIMEOUT` | `300` | Seconds for every member pod to appear in the cluster record after `createCluster`. Booting is then bounded by `CLUSTER_BOOT_TIMEOUT`. |
| `CLUSTER_BOOT_TIMEOUT` | `1500` | Seconds for every member pod to answer SSH, image pull included (one deadline shared by all nodes; they boot in parallel). |
| `PROBE_HEARTBEAT_SEC` | `60` | While SSH probes keep failing, print a progress line (elapsed, pull stage, last error) this often. `0` disables it. |
| `MONITORING_WAIT_TIMEOUT` | `240` | Seconds for each monitoring wait on a node: supervisord programs, Grafana health, Prometheus scraping every node. |
| `GRAFANA_PROXY_TIMEOUT` | `180` | Seconds for Grafana to answer `/api/health` through the public proxy. |
| `CLUSTER_REQUIRE_DCGM` | `1` | `0` drops dcgm-exporter from the required programs and Prometheus jobs, for GPUs without DCGM support (some GeForce cards on dev). |
| `CLUSTER_MAX_NODE_PRICE` | `0` | Highest per-node hourly cluster price to buy; `0` means no cap. A GPU type over it, or whose price can't be read, counts as no capacity (so `CLUSTER_POD_FALLBACK` takes over). CI sets `25`: only 8×A100 nodes on prod. |
| `CLUSTER_POD_FALLBACK` | `0` | `1` re-tests a cluster group that found no Instant Cluster capacity (it ended SKIP after its retries) on a single ordinary GPU pod. The pod result replaces the SKIP and is marked "single-pod fallback"; multi-node checks (head node, Prometheus across nodes, Slurm) do not run. CI sets it. |
| `CLUSTER_POD_FALLBACK_MAX_PRICE` / `CLUSTER_POD_FALLBACK_MIN_VRAM_GB` | `1.0` / `16` | Per-pod budget filters for the fallback's GPU candidates (cheapest first, Nvidia; the group's `exclude_instances` still apply). |
| `SKIP_RETRY_BACKOFF` | `linear` | `linear`: retry round N waits N × `SKIP_RETRY_DELAY`; `fixed`: every round waits `SKIP_RETRY_DELAY`. Smoke-test action input `skip-retry-backoff`. |
| `CLOUD_TYPE` | `SECURE` | `SECURE`, `COMMUNITY`, both as a comma list, or `ALL`. Multiple tiers are planned and swept in one invocation — see [CUDA axis](#cuda-axis). |
| `DISK_GB` | `100` | Container disk size for GPU pods. |
| `CPU_DISK_GB` | `20` | Container disk size for CPU pods. Runpod caps this per CPU flavor (20 GB on the cheapest, 30 GB on larger ones); 20 is the universal safe value. |
| `CPU_CANDIDATES` | `""` (uses `cpu-secure,cpu-community`) | CPU "instance candidates". The flavor comes from `pick_cpu_flavor()`; what varies between candidates is placement — cloud (SECURE vs COMMUNITY) and optional data centres. Each label becomes one candidate iterated by the same per-instance retry loop GPU groups use, so when SECURE is saturated COMMUNITY almost always has free CPU capacity. Format: `label:CLOUD[:DC1+DC2+…],label:CLOUD[:DC_CSV],…` (use `+` not `,` to separate DC ids inside one candidate so the outer csv stays unambiguous). CLOUD must be SECURE or COMMUNITY. Malformed entries are silently dropped; an empty/all-broken value falls back to the default 2-candidate list. |
| `RUNPOD_API_KEY` | _(from `~/.runpod/config.toml`)_ | Bearer token for every REST API v2 call. Set this in CI / containers without a config file. |
| `MAX_CUDA_COMBOS` | `120` | Cap on the (GPU, CUDA) fan-out. Jobs past it are dropped with a warning so a stray `cuda_versions: all` can't run for a day. |
| `SPEND_CAP_USD` | `0` (off) | Total USD the run may spend on GPU pods, from catalog $/hr × pod lifetime. Each pod reserves `SPEND_RESERVE_MINUTES` of its price before it is created; a pod that doesn't fit is never created and its job is SKIP (`spend cap reached`). With a cap, jobs are reordered so every (image, GPU) gets its newest CUDA version before any gets a second. Spend is printed in the summary and written to the results JSON. |
| `SPEND_RESERVE_MINUTES` | `30` | Minutes of a GPU's price held per pod under `SPEND_CAP_USD`, and that pod's lifetime limit: a pod still running when its hold runs out is deleted and its job is SKIP (`spend cap`), never FAIL. Size it to `CREATE_TIMEOUT` plus the checks, or slow pods come back untested. |
| `DEDUPE_CLOUD_TIERS` | _(off)_ | With several tiers, plan each (image, GPU, CUDA) job once, in the first tier that offers it (SECURE before COMMUNITY). For compatibility sweeps, where the tier says nothing about the image. |
| `POD_NAME_SUFFIX` | _(empty)_ | Alphanumeric suffix appended to every pod name, so a CI run can find and delete exactly its own leftovers. `reap-pods.yml` still reads the epoch from field 2. |
| `CPU_VCPU_COUNT` | `4` | vCPUs requested for CPU pods. Must be a power of two inside the chosen flavor's `vcpu.min..max`. |
| `CPU_FLAVOR_ID` | _(empty)_ | Pin a CPU flavor (e.g. `cpu3c`) instead of auto-picking the cheapest fitting one from `GET /v2/catalog/cpus`. |
| `SMOKE_RESULTS_JSON` | _(empty)_ | Path to write the machine-readable result report to. Empty = don't write it. The markdown step summary is written regardless. |
| `REGISTRY_AUTH_ID` | _(empty)_ | Registry credential id to attach to every pod. Skips the name lookup. |
| `REGISTRY_AUTH_NAME` | _(empty)_ | Display name to look up via `GET /v2/registries`. Empty = anonymous pulls; a name the account doesn't have exits 1 before any pod is created. |
| `DWELL_SEC` | `60` | Extra seconds to wait after SSH becomes reachable, then re-probe SSH to catch containers that boot, accept SSH, then crash. Set 0 to skip the re-probe. |
| `CREATE_TIMEOUT` | `600` | Max seconds to wait for SSH to become reachable. Raise for ROCm workflows (`create-timeout: "1200"` on the action) — the official `rocm/pytorch:*` base images are 30-50GB and routinely take 8-15 minutes to pull. |
| `POLL_INTERVAL` | `10` | Poll cadence for SSH probes. |
| `MAX_PARALLEL` | `1` | How many images to smoke-test concurrently. Each worker holds at most one pod, so this caps simultaneous live pods. Keep modest to avoid Runpod rate limits and surprise bills. |
| `CREATE_RETRIES` | `3` | Retry pod-create up to N times on transient Runpod 5xx errors (`Something went wrong`, 502/503). Capacity shortages are NOT retried. |
| `CREATE_RETRY_BACKOFF` | `10` | Seconds between retries (linear backoff). |
| `SKIP_RETRIES` | `5` | Extra rounds for jobs that ended SKIP / UNVERIFIED. `0` disables. Ignored under `ON_SKIP=pass`. |
| `SKIP_RETRY_DELAY` | `300` | Base wait before a retry round; round N waits N × this. |
| `STALL_HINT_AFTER` | `180` | Seconds without an SSH endpoint before the script prints a hint about slow pulls / possible Docker Hub rate limit. |
| `LOG_ERROR_SCAN` | `1` | `1`/`0` — scan REST API v2 container logs for error markers after the functional checks. |
| `LOG_ERROR_PATTERN` | `\berr(or)?s?\b\|\bcrash(ed\|es\|ing)?\b` | Case-insensitive regex used by the container-log scan. |
| `LOG_API_TAIL` | `1000` | Number of historical lines to fetch from the REST API v2 log stream. |
| `LOG_API_TAIL_VERBOSE` | `5000` | Backfill window for a group running `test_comfyui_manager`. That step logs a full pip resolve and a ComfyUI reboot before the scan, which would push the boot markers out of the default window. 5000 is the API's maximum. |
| `SYS_LOG_ERROR_PATTERN` | error/failure/crash regex | Case-insensitive regex for host-side REST API system-log diagnostics during a failed boot. |
| `SSH_LOG_FETCH` | `1` | `1`/`0` — fetch only the GPU SMI diagnostic over SSH. Container logs use REST API v2. |
| `RUNPOD_SSH_KEY` | _(empty)_ | Path to the private key matching a public key registered on the account (`startSsh` injects those as `PUBLIC_KEY`). Auto-discovered from `~/.runpod/ssh/` and `~/.ssh/` if unset. Must be mode `600`. |
| `JUPYTER_WAIT_TIMEOUT` | `30` | Seconds the in-pod Jupyter probe waits for `:8888` to bind. |
| `JUPYTER_PROXY_TIMEOUT` | `60` | Seconds the proxy probe retries while Runpod's ingress registers the new pod. |
| `PORT_WAIT_TIMEOUT` | `300` | Seconds the SSH diagnostic probe waits for a `test_ports` service to bind and return HTTP 200. |
| `PORT_PROXY_TIMEOUT` | `300` | Seconds the public-proxy check retries each `test_ports` service before failing. |
| `COMFYUI_PORT` | `8188` | HTTP port exposed for the ComfyUI public-proxy checks. |
| `COMFYUI_WORKFLOW` | `tests/comfyui/workflows/gsl_starter_1_1.api.json` | API workflow submitted by the functional test. |
| `COMFYUI_MODELS_MANIFEST` | `tests/comfyui/models.json` | Models provisioned through ComfyUI-RunpodDirect before the workflow runs. |
| `COMFYUI_WAIT_TIMEOUT` | `300` | Maximum wait for ComfyUI `/system_stats`. |
| `COMFYUI_ROUTES_TIMEOUT` | `120` | Maximum wait for ComfyUI-RunpodDirect routes. |
| `COMFYUI_DOWNLOAD_TIMEOUT` | `1800` | Maximum wait for each functional-test model download. |
| `COMFYUI_GEN_TIMEOUT` | `600` | Maximum wait for workflow execution and its image output. |
| `COMFYUI_SAVE_DIR` | _(empty)_ | Directory where validated ComfyUI PNGs are retained for artifact upload. |
| `BLENDER_SAVE_DIR` | _(empty)_ | Directory where the frames the `test_blender` check rendered are kept, one folder per pod, pass or fail. The composite action uploads them when `save-blender-images: "true"`. |
| `COMFYUI_MANAGER_NODE_MANIFEST` | `tests/comfyui/manager_node.json` | Node pack `test_comfyui_manager` installs, with the class it verifies. |
| `COMFYUI_MANAGER_READY_TIMEOUT` | `180` | Maximum wait for the ComfyUI-Manager API, which loads after ComfyUI. |
| `COMFYUI_MANAGER_QUEUE_TIMEOUT` | `240` | Maximum wait for a `queue/task` or `queue/start` POST. The first task of a batch makes Manager snapshot the system inside the request handler (a git fetch of the ComfyUI remote and a `pip freeze` subprocess), so these POSTs can take minutes. |
| `COMFYUI_MANAGER_INSTALL_TIMEOUT` | `900` | Maximum wait for the install task to drain the queue. |
| `COMFYUI_MANAGER_VERIFY_TIMEOUT` | `300` | Maximum wait for the installed node class to appear in `/object_info` after the reboot. |

Pods created for `test_comfyui` get `COMFYUI_PASSWORD=smoke-comfyui-password` (`config.COMFYUI_TEST_PASSWORD`) and `FILEBROWSER_PASSWORD=smoke-filebrowser-password` (`config.FILEBROWSER_TEST_PASSWORD`), since the image starts neither ComfyUI nor FileBrowser (probed on 8080) without one.


## Functional check

Runs over SSH after the container is reachable. **The check is selected
by inspecting the image REF, not the manifest group name** — so new
groups don't silently skip the check:

- image has `rocm` in ref
  → `rocm-smi` GPU enumeration + optional `hipcc --version`. Matched
  first so ROCm-pytorch images (built from `rocm/pytorch:*` where torch
  lives in a conda env not visible to the system `python`) don't get
  routed into the torch-import path and falsely fail with
  `ModuleNotFoundError`.
- image has `pytorch` / `torch\d` in ref
  → `torch.cuda.is_available` + matmul on device (catches broken drivers,
  missing libs, mismatched toolkit/driver versions). NVIDIA only at this
  point — ROCm was already handled above. With `test_torch_packages: true`
  the check continues into a torchvision `nms` and a torchaudio `resample`
  on the GPU, and a torchcodec WAV round trip on torch 2.9+: all three are
  installed from their own wheel indexes and carry compiled extensions
  pinned to a torch and CUDA version, so a mismatch only shows up on import
  or first use. Opt-in because not every image matching this rule ships
  them. torchcodec is gated on the torch version because that is the rule
  the images follow, not because the check probes for it.
- image has `cuda` / `cu\d` (but no torch markers)
  → `nvidia-smi -L` + driver/memory query + `nvcc --version`. Covers base
  GPU images and `autoresearch` (whose torch is in a venv not reachable
  from the system Python we SSH into).
- otherwise (no GPU markers)
  → no check. Pod must still boot and survive `DWELL_SEC`.


## Hygiene checks

<a id="hygiene-checks"></a>

Nine opt-in checks that look at how an image is **assembled** rather than at
whether it boots. They exist because the failures they catch are invisible to
every other step: the pod starts, the GPU works, and the defect only surfaces
for a user weeks later, or in the next scan.

| check | manifest field | what it catches |
|---|---|---|
| `pip check` | `test_pip_check` (+ `pip_check_allow`) | a bumped pin that no longer satisfies something already in the image |
| virtualenv | `test_virtualenv` | a pinned virtualenv that stopped supporting one of the shipped interpreters |
| python path | `test_python_path` | an interpreter added without the sitecustomize filter, so apt's `python3-*` modules shadow its pip packages; or `python3` no longer pointing at the same interpreter as `python` |
| uv | `test_uv` | a vendor base re-introducing a pip-installed uv that shadows the pinned binary |
| system CA store | `test_ca_certs` (+ `revoked_ca_names`) | a `--only-upgrade ca-certificates` that exited 0 without upgrading anything |
| certifi bundle | `test_python_tls` (+ `python_tls_venv`) | the same revoked root still trusted by `pip` and `requests`, which never read the system store |
| dcgm-exporter | `test_dcgm_exporter` | the exporter binary failing against the image's libdcgm, or a label renamed upstream, either of which leaves the Grafana dashboards empty |
| Burn | `test_burn` | the CUDA backend not finding nvrtc, the Vulkan loader not finding the NVIDIA driver through the EGL ICD the image adds, or the evcxr Jupyter kernel missing |
| Blender | `test_blender` | OptiX libraries not mounted, Cycles left on the CPU, EEVEE on a software renderer, the MCP endpoint refusing proxied requests or listing tools it should not, or the Serverless handler or worker start failing |

Two things are deliberate about this design.

**The checks are opt-in, not auto-detected.** A check that skips itself when
an image lacks Python reports a pass it never performed. Leaving the flag off
is a decision someone made in the manifest; a silent skip is one nobody made.

**The two CA checks are separate flags.** They look at two different trust
stores. `apt-get install --only-upgrade ca-certificates` fixes the system
store, which curl, apt and git read; it does nothing to the certifi bundle,
which Python reads. An image can pass one and fail the other, and in the case
that motivated these checks it would have.

When a root is revoked, add it to `REVOKED_CA_NAMES` in
`runpod_smoke/checks.py`, and raise `min_ca_certs_version` in the workflows
to the package that carries the distrust. Name the individual root, not the
family: distrust is decided per root, and Ubuntu's `ca-certificates` ships
`emSign ECC Root CA - G3` disabled while still trusting C1, C3 and G1 — a
bare `emSign` fails on three roots nobody revoked. Underscores and spaces
are equivalent when matching, so one spelling covers both the `openssl`
subject form and the certificate filenames. `revoked_ca_names:` in a
manifest overrides the list for one group, for a one-off run.

`pip_check_allow` entries are plain substrings, not patterns. Keep each one
narrow enough to name a single known conflict: `datasets 4.4.1 has
requirement fsspec` and not `datasets`, so a *new* conflict in the same
package still fails the run.

## Jupyter check (opt-in via manifest `test_jupyter: true`)

The public proxy is checked first. If it returns HTTP 200, the service is
both running and exposed as `8888/http`, so SSH is skipped. On failure the
test SSHes in and probes `/api/status` to distinguish a Jupyter startup
problem from an HTTP exposure/proxy problem.


## Instant Cluster tests (pytorch-cluster)

`runpod/pytorch-cluster` is meant to run as an Instant Cluster: `node-0` is
the head and additionally runs Prometheus + Grafana. A pod cannot show that,
so a `cluster: true` group provisions a real cluster per attempt through
GraphQL (`createCluster` → checks → `deleteCluster`). Clusters bill every
node, so on prod a cluster group only runs with `ALLOW_PROD_CLUSTERS=1`; CI
sets it. For a local run, dev is the cheaper choice:

```bash
export RUNPOD_ENV=dev RUNPOD_API_KEY=<dev key>   # SSH key registered on the dev account
# or, on prod: export RUNPOD_API_KEY=<prod key> ALLOW_PROD_CLUSTERS=1
cat > cluster.yaml <<'YAML'
pytorch_cluster:
    images:
    - runpod/pytorch-cluster:1.4.0-cu1281-torch280-ubuntu2404
    cluster: true
    cluster_nodes: 2
    exclude_instances:
    - "*GB10*"
YAML
python3 tests/test_images.py cluster.yaml
```

Without `instances:`, candidates are every GPU type the cluster catalog
offers, cheapest node first (GB10 is arm64, hence the exclude). Each
attempt checks, failing on the first problem with the node named:

1. **SSH** on every node — the usual readiness probe, per member pod.
2. **Rank** — `hostname -s` is `node-<clusterIdx>`; the image decides
   head vs worker from `node-0`.
3. **CUDA** functional check and **Jupyter** (public proxy first) on every node.
4. **Monitoring** — workers run node_exporter + dcgm-exporter and *not*
   Prometheus/Grafana; the head runs all five, Grafana and Prometheus are
   healthy, and Prometheus reports every node's exporters `up`. That last
   check is what proves the multi-node wiring (`/etc/hosts` peers →
   `prometheus.yml`), not just one healthy pod.
5. **Grafana on the head via the public proxy** (`<pod>-8889.<proxy>`):
   `/api/health` ok, `?token=<JUPYTER_PASSWORD>` logs in through the auth
   proxy, no token is refused, and a query through the Prometheus
   datasource returns series.
6. **Slurm**, on SLURM clusters only (head): every node registers and goes
   `idle` in `sinfo`, and `srun -N<nodes> hostname -s` runs on each one.
   The image ships the Slurm the platform's `slurm-init.sh` starts, so this
   is what tests that build. A TRAINING cluster has no Slurm and no Slurm
   row in the table.
7. Opted-in hygiene checks (head only), log scan, dwell, SSH re-probe.

Every attempt that created a cluster gets a table of every check per node,
printed under `CLUSTER CHECKS` after the SUMMARY. A check that was never
reached says `not run`, and `-` marks a head-only check on a worker:

```
PASS  runpod/pytorch-cluster:1.5.0-cu1281-torch280-ubuntu2404
  cluster krwetbsrhnbc0j  |  SLURM  |  2 nodes x 2x NVIDIA GeForce RTX 4090  |  MFS-1  |  2m13s

  check                           node-0 (head)  node-1
  ------------------------------  -------------  -----------
  SSH ready                       ok 0s proxy    ok 0s proxy
  hostname / rank                 ok             ok
  CUDA / torch                    ok             ok
  Jupyter via proxy               ok             ok
  monitoring services             ok             ok
  Prometheus scrapes all nodes    ok             -
  Grafana via proxy :8889         ok             -
  Slurm: nodes idle, srun on all  ok             -
  CA trust store                  ok             -
  certifi / python TLS            ok             -
  log scan                        ok             ok
  alive after 60s                 ok             ok
```

The cluster is deleted in a `finally` and by the same atexit/signal handler
as pods. `.github/workflows/reap-clusters.yml` is the backstop: hourly, it
runs `reap_clusters.py --delete` against prod and dev for `smoketest-*`
clusters older than 90 minutes.

In CI, the `cluster` leg of `base.yml`'s `test-pytorch-cluster` job (one
job with the per-pod legs, so the release gate waits on it) runs this on **prod**
(`ALLOW_PROD_CLUSTERS=1`) for the cu1281 build with `profile: cluster` and
`cluster-types: SLURM,TRAINING` (the smoke-test action's input for
`cluster_types`): 2 nodes of the cheapest GPU type Instant Clusters offer.
It uses the same `TESTING_RUNPOD_API_KEY` / `TESTING_RUNPOD_SSH_PRIVATE_KEY`
secrets as the pod smoke tests and skips with a warning without them.

Prod cluster nodes are 8-GPU (2 nodes of A100 ≈ $42/hr and up) and are
usually all reserved. CI caps the node price at $25/hr
(`CLUSTER_MAX_NODE_PRICE`, so only A100; a pricier type counts as no
capacity), retries 5 times, 300 s apart
(`skip-retry-backoff: fixed`, about 25 minutes, nothing billed), and then
falls back to a single pod (`CLUSTER_POD_FALLBACK=1`, ≤ $1/hr). The image is
still tested; a warning and the **SINGLE-POD FALLBACK** section of the
summary say why it fell back (cluster GPU types and types tried, rounds,
minutes), which pod it ran on, every check with its result, and the cluster
checks that could not run on one pod.

## Unit tests

The logic that decides what to create and how to classify a failure is
covered by `unittest` — no network, no credentials, no pods:

```sh
cd tests && python3 -m unittest discover -s unit -t .
```

`.github/workflows/harness-tests.yml` runs it on every PR that touches
`tests/`, plus a contract check on the manifest generator. The paid
end-to-end coverage stays the per-family smoke test in `release.yml`, whose
path filters include `tests/**` so a harness change rebuilds and re-tests
every image family rather than none.


## Running in CI

The composite action at
[`.github/actions/smoke-test/action.yml`](../.github/actions/smoke-test/action.yml)
wraps everything in this script needs for a clean CI run:

1. Exports the Runpod API key (`runpod-api-key` input) as
   `RUNPOD_API_KEY` for every later step. No CLI to install.
2. Writes the `ssh-private-key` input to `~/.ssh/id_runpod` and exports
   `RUNPOD_SSH_KEY` so the in-pod CUDA probe and log fetch work.
3. Generates a manifest from the `image-refs` JSON array using
   `.github/scripts/generate_test_manifest.py`, applying the
   `profile`, `budget-usd-per-hour`, `min-vram-gb`, `manufacturer`,
   `test-jupyter`, `test-ports`, `test-comfyui`,
   `test-comfyui-functional`, `check-all-gpu`, `instances`,
   `cuda-versions`, `min-cuda-version`, `exclude-instances`, and
   `exclude-instances-for` inputs.
   `instances` and `check-all-gpu` are mutually exclusive — passing both
   fails the generator instead of silently ignoring one.
4. Invokes `python3 tests/test_images.py <generated-manifest>` with
   `MAX_PARALLEL=<max-parallel>`, `CLOUD_TYPE=<cloud-type>`,
   `ON_SKIP=<on-skip>`, `SKIP_RETRIES=<skip-retries>`,
   `SKIP_RETRY_DELAY=<skip-retry-delay>`, `CREATE_TIMEOUT=<create-timeout>` and
   `REGISTRY_AUTH_NAME=<registry-auth-name>` (empty by default, i.e.
   anonymous pulls). A failed
   image makes the smoke-test action fail, which prevents a release from
   being created.

Typical caller (from a per-image-family build workflow):

```yaml
- uses: ./.github/actions/smoke-test
  with:
    image-refs: ${{ toJSON(steps.bake.outputs.image-refs) }}
    profile: gpu                            # base = split CPU/GPU (only for runpod/base) | gpu = single base_gpu group (everything else)
    runpod-api-key: ${{ secrets.RUNPOD_API_KEY }}
    ssh-private-key: ${{ secrets.RUNPOD_SSH_KEY }}
    budget-usd-per-hour: "1.0"
    min-vram-gb: "16"
    manufacturer: Nvidia
    test-jupyter: "true"
    exclude-instances: |          # fnmatch on GPU DISPLAY names
      B200                        # ("*Blackwell*" matches nothing —
      B300                        #  display names don't contain it)
      RTX PRO *
    max-parallel: "3"

    # Opt in to the GPU x CUDA matrix (see "CUDA axis"):
    # check-all-gpu: "true"
    # cuda-versions: all
    # upload-results-json: "true"
```

The full input reference lives in the action's own `description:`
fields.


## Troubleshooting

| symptom in logs | likely cause | fix |
|---|---|---|
| `no Runpod API key — set RUNPOD_API_KEY…` | key missing from env and `~/.runpod/config.toml` | `export RUNPOD_API_KEY=<KEY>` |
| `Runpod API rejected the key (HTTP 401…)` | key expired or lacks pod-management permission | regenerate at <https://www.runpod.io/console/user/settings> |
| `warn: no GPU catalog` | `GET /v2/catalog/gpus` failed — usually a bad/absent key | fix the key; budget and `check_all_gpu` selection are disabled without it |
| `registry auth '<name>' not found in this Runpod account` | `REGISTRY_AUTH_NAME` doesn't match any credential — typo, or a different account than the one that has it | the error lists the names the account does have; fix the name or add the credential in the Runpod console |
| `unauthorized: incorrect username or password` in the pod's system log | the attached credential's Docker Hub login is stale (common after switching accounts) | replace the token on that credential in the Runpod console, or drop `REGISTRY_AUTH_NAME` to pull our public images anonymously |
| every pod SKIPs with an SSH failure | private key not mode `600`, or its public half isn't registered | `chmod 600 <key>`; verify the fingerprint appears in `GET /v2/account/ssh-keys` |
| `no ssh endpoint assigned yet` for the whole timeout | the pod never got a machine, so neither `ssh.direct` nor `ssh.proxy` exists | genuine provisioning failure — retry, or check the pod in the console. A missing *direct* port alone no longer causes this: the proxy is used instead |
| `cuda_versions is set but none of the N candidate GPUs reports any CUDA version in the SECURE cloud` | CUDA axis on a ROCm/AMD sweep, or every candidate lives in the other cloud tier | drop `cuda_versions` for ROCm — the axis is NVIDIA-only; otherwise rerun with the other `CLOUD_TYPE` |
| `GPU not covered: not offered in the SECURE cloud` | community-only GPU (all GeForce cards, both V100s, `A100 SXM 40GB`) — `cudaVersions` is scoped to `CLOUD_TYPE` | use `CLOUD_TYPE=ALL` to sweep both tiers in one run; the note says `(covered by the COMMUNITY pass)` when it already did |
| every group says `no capacity on any of N candidate instance type(s)` | budget too low / VRAM too high / region saturated | raise `max_price_per_hour`, drop `min_vram_gb`, or set explicit `instances:` |
| only the `base_cpu` group says `no capacity` while GPU groups pass | the cloud(s) you target don't have CPU capacity right now | by default we already try SECURE then COMMUNITY. If both are full, add DC-pinned candidates: `CPU_CANDIDATES="cpu-secure:SECURE,cpu-community:COMMUNITY,cpu-eu:COMMUNITY:EU-RO-1+EU-NL-1,cpu-us:COMMUNITY:US-OR-1"` |
| pod stays in `ssh endpoint not assigned yet` past `STALL_HINT_AFTER` | slow image pull or Docker Hub `toomanyrequests` | add registry auth, reduce `MAX_PARALLEL`, or wait 6 h for the Hub rate limit to reset |
| `ssh_probe=FAIL — Permission denied (publickey)` | wrong SSH key | export `RUNPOD_SSH_KEY=/path/to/private/key` whose public half is on the Runpod account |
| `no kernel image is available for execution on the device` on a Blackwell GPU | PyTorch ≤ 2.6 has no `sm_100`/`sm_120` kernels, and torchvision from the cu129 index has none either | add `exclude_instances: ["B200*", "B300*", "RTX 5090", "RTX PRO *", "PRO 6000 MIG *"]` — the display names never contain the word `Blackwell`, and a bare `B300` misses `B300 MIG 34GB` |
| `nvidia-container-cli: requirement error: unsatisfied condition: cuda>=X.Y` in pod logs | image needs a newer driver than the host has | set `min_cuda_version: "X.Y"` in the manifest (only needed for tags without a `cuXYZW`/`cudaXYZW` marker) |
| `jupyter check (in-pod) FAILED -- start.sh did not bring up JupyterLab` | `start.sh` is launching Jupyter with the wrong Python interpreter (the system `python3` can differ from `python` → 3.12, e.g. 3.14 on Ubuntu 26.04) | fix `container-template/start.sh` to use `python -m jupyter lab` |
| `jupyter check (public proxy) FAILED` but in-pod check passed | port exposed as `8888/tcp` instead of `8888/http`, OR proxy hasn't registered the pod yet | check `pod create --ports` arg; bump `JUPYTER_PROXY_TIMEOUT` if proxy is just slow |
| script hangs at `Cleaning up N leftover pod(s)…` | Runpod API is slow to respond to delete | wait it out; the `reap-pods.yml` cron sweeps anything we miss (`--terminate-after` is unreliable — dropped for CPU pods, not honored promptly for GPU — so don't count on it) |


## Exit code

`0` only when every image PASSed, OR when only SKIPs happened and
`ON_SKIP ∈ {warn, pass}`. `1` if any image FAILed (broken container —
always fatal), if any image came back UNVERIFIED under
`ON_SKIP ∈ {fail, warn}`, or if any image SKIPped under the default
`ON_SKIP=fail`. A run that produced **no result rows at all** also exits
`1` whatever `ON_SKIP` says: nothing was attempted, so nothing passed.

SKIPs mean the smoke test never actually ran on the image (Runpod had no
capacity on every candidate, or the pod never became addressable)
— that's effectively zero validation, so the default is strict.
Override with:

* `ON_SKIP=warn` to keep the job green but get a GitHub Actions warning
  annotation in the PR check tab (visible signal without blocking the PR).
* `ON_SKIP=pass` to fully suppress the signal (no annotation at all).

Unknown values silently coerce to `fail`.
