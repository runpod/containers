"""Pod creation, lifecycle tracking, signal-safe cleanup, registry auth.

Everything here talks to REST API v2 (see api.py) — no runpodctl.

Owns the `ACTIVE_POD_IDS` set + lock — the source of truth for "what's
still alive on Runpod" across all workers. atexit + SIGINT/SIGTERM
handlers are installed at import time so anything we leak on crash
gets terminated.
"""

from __future__ import annotations

import atexit
import signal
import sys
import threading
import time
from typing import Callable, Optional

from . import api, config
from .checks import (
    SshEndpoint,
    container_progress,
    pod_stage,
    ssh_probe,
    system_log_errors,
)
from .instances import detect_cuda_version, pick_cpu_flavor
from .log import log


# ---------------------------------------------------------------------------
# Active-pod tracking + signal-safe cleanup
# ---------------------------------------------------------------------------

# Set of pod IDs that are currently alive across all workers. Used by
# signal handlers / atexit to ensure NOTHING leaks when the script dies.
# Guarded by a lock so parallel workers can register/deregister safely.
ACTIVE_POD_IDS: set[str] = set()
_active_pods_lock = threading.Lock()


def register_pod(pod_id: str) -> None:
    with _active_pods_lock:
        ACTIVE_POD_IDS.add(pod_id)


def unregister_pod(pod_id: str) -> None:
    with _active_pods_lock:
        ACTIVE_POD_IDS.discard(pod_id)


def _terminate_pod(pod_id: str) -> tuple[bool, str]:
    """DELETE the pod. 404 counts as success — it's already gone."""
    status, data = api.request_with_retries(
        "DELETE", f"/pods/{pod_id}", timeout=30
    )
    if 200 <= status < 300 or status == 404:
        return True, ""
    return False, api.error_detail(status, data)


def cleanup_pod(pod_id: str) -> None:
    """Delete a single pod and unregister it from the tracking set."""
    if not pod_id:
        return
    log(f"Cleaning up pod {pod_id}...")
    ok, detail = _terminate_pod(pod_id)
    if not ok:
        # Loud, because a pod we failed to delete keeps billing until
        # reap-pods.yml catches it.
        log(f"  WARNING: could not delete {pod_id}: {detail}")
    unregister_pod(pod_id)


# Extra teardown run by cleanup_all before the pod sweep — cluster.py
# registers its cluster deletion here, so one atexit/signal path covers both
# without pod.py importing cluster.py (which imports pod.py).
_CLEANUP_HOOKS: list[Callable[[], None]] = []


def register_cleanup_hook(hook: Callable[[], None]) -> None:
    _CLEANUP_HOOKS.append(hook)


def cleanup_all() -> None:
    """Delete every cluster and pod still tracked as active. Used at exit /
    on signal."""
    for hook in _CLEANUP_HOOKS:
        try:
            hook()
        except Exception as exc:  # noqa: BLE001
            log(f"  cleanup hook failed: {exc}")
    with _active_pods_lock:
        leftover = list(ACTIVE_POD_IDS)
    if not leftover:
        return
    log(f"Cleaning up {len(leftover)} leftover pod(s)...")
    for pid in leftover:
        try:
            ok, detail = _terminate_pod(pid)
            if not ok:
                log(f"  WARNING: could not delete {pid}: {detail}")
        except Exception as exc:  # noqa: BLE001
            log(f"  failed to delete {pid}: {exc}")
        unregister_pod(pid)


atexit.register(cleanup_all)


def _signal_handler(signum: int, _frame) -> None:
    log(f"Caught signal {signum}, cleaning up...")
    cleanup_all()
    sys.exit(130)


for _sig in (signal.SIGINT, signal.SIGTERM):
    signal.signal(_sig, _signal_handler)


# ---------------------------------------------------------------------------
# Registry auth discovery
# ---------------------------------------------------------------------------


def list_registries() -> Optional[list[dict]]:
    """Registry credentials on the account, or None if the call failed.

    Resolution by name is the caller's job: a credential is never picked
    implicitly, because the wrong Docker Hub login turns a public pull
    into `unauthorized: incorrect username or password` inside the pod.
    """
    status, data = api.request_with_retries("GET", "/registries", timeout=30)
    if not (200 <= status < 300) or not isinstance(data, dict):
        return None
    registries = data.get("registries")
    return registries if isinstance(registries, list) else None


# ---------------------------------------------------------------------------
# Pod create / state
# ---------------------------------------------------------------------------


def _resolve_min_cuda(image: str, group: Optional[str]) -> Optional[str]:
    """Pick the CUDA floor and log which source won.

    An explicit manifest value wins; the image tag is the fallback. Without
    a floor a cu130 image can land on a 12.x driver and die with
    `nvidia-container-cli: cuda>=13.0`.
    """
    tag_cuda = detect_cuda_version(image)
    manifest_cuda = config.GROUP_MIN_CUDA.get(group) if group else None
    if manifest_cuda and tag_cuda and manifest_cuda != tag_cuda:
        log(
            f"min-cuda-version: requested '{manifest_cuda}' overrides "
            f"tag-derived '{tag_cuda}'",
            indent=1,
        )
    elif tag_cuda and not manifest_cuda:
        log(
            f"min-cuda-version: none requested, derived '{tag_cuda}' "
            "from the image tag",
            indent=1,
        )
    elif manifest_cuda and not tag_cuda:
        log(
            f"min-cuda-version: requested '{manifest_cuda}' (tag has "
            "no CUDA marker to derive from)",
            indent=1,
        )
    return manifest_cuda or tag_cuda


def create_pod(
    image: str,
    gpu_id: str,
    name: str,
    *,
    compute_type: str = "GPU",
    group: Optional[str] = None,
    test_jupyter: bool = False,
    test_ports: Optional[list[int]] = None,
    cloud_type: Optional[str] = None,
    data_center_ids: str = "",
    allowed_cuda_versions: Optional[list[str]] = None,
) -> tuple[Optional[str], str, str]:
    """Create a pod via `POST /v2/pods`.

    Returns `(pod_id, kind, detail)`:
      * success      -> (id,   "",            "")
      * no capacity  -> (None, "UNAVAILABLE", detail)
      * retry me     -> (None, "TRANSIENT",   detail)
      * give up      -> (None, "FATAL",       detail)

    compute_type='GPU' targets `gpu_id`; 'CPU' picks a flavor from the CPU
    catalog (v2 requires an explicit `cpu.id` + `vcpuCount`, unlike the old
    CLI which let Runpod choose).

    `cloud_type` overrides `config.CLOUD_TYPE` for this call only — used by
    the CPU-candidate loop to try SECURE then COMMUNITY. `data_center_ids`
    is a csv that, when non-empty, pins placement.

    `allowed_cuda_versions` pins the host to those exact CUDA versions.
    Mutually exclusive with the derived floor: the API rejects
    `allowedCudaVersions` and `minCudaVersion` together with a 400.

    NOTE: v2 has no `terminateAfter`, so there is no server-side deadline
    to fall back on any more — reap-pods.yml is the only backstop.
    """
    disk_gb = config.CPU_DISK_GB if compute_type == "CPU" else config.DISK_GB
    ports = ["22/tcp"]
    if test_jupyter:
        ports.append("8888/http")
    for test_port in test_ports or []:
        spec = f"{test_port}/http"
        if spec not in ports:
            ports.append(spec)

    body: dict = {
        "name": name,
        "image": image,
        "cloud": (cloud_type or config.CLOUD_TYPE).upper(),
        "disk": disk_gb,
        "ports": ports,
        # Injects PUBLIC_KEY from the account's registered keys, which is
        # what makes the SSH readiness probe work.
        "startSsh": True,
    }
    if data_center_ids:
        body["dataCenterIds"] = [
            d.strip() for d in data_center_ids.split(",") if d.strip()
        ]
    env = {}
    if test_jupyter:
        env["JUPYTER_PASSWORD"] = config.JUPYTER_TEST_PASSWORD
    # The ComfyUI image starts neither ComfyUI nor FileBrowser without a
    # password, and its workflow probes FileBrowser on 8080. FileBrowser's
    # login page answers 200, so the port check needs no sign-in.
    if group and config.GROUP_TEST_COMFYUI.get(group, False):
        env["COMFYUI_PASSWORD"] = config.COMFYUI_TEST_PASSWORD
        env["FILEBROWSER_PASSWORD"] = config.FILEBROWSER_TEST_PASSWORD
    # runpod/blender does not start its MCP endpoint without a token.
    if group and config.GROUP_TEST_BLENDER.get(group, False):
        env["BLENDER_MCP_TOKEN"] = config.BLENDER_TEST_MCP_TOKEN
    # runpod/vllm-openai does not start vLLM without a key or a model.
    if group and config.GROUP_TEST_VLLM.get(group, False):
        env["VLLM_API_KEY"] = config.VLLM_TEST_API_KEY
        body["cmd"] = list(config.VLLM_TEST_CMD)
    if env:
        body["env"] = env
    if config.REGISTRY_AUTH_ID:
        body["registry"] = config.REGISTRY_AUTH_ID

    if compute_type == "CPU":
        flavor_id, vcpu = pick_cpu_flavor()
        if not flavor_id:
            return None, "FATAL", (
                "no CPU flavor available from GET /v2/catalog/cpus — set "
                "CPU_FLAVOR_ID to choose one explicitly"
            )
        body["cpu"] = {"id": flavor_id, "vcpuCount": vcpu}
    else:
        gpu: dict = {"id": gpu_id, "count": 1}
        if allowed_cuda_versions:
            gpu["allowedCudaVersions"] = list(allowed_cuda_versions)
            log(
                "allowedCudaVersions: pinned to "
                f"{', '.join(allowed_cuda_versions)}",
                indent=1,
            )
        else:
            cuda_version = _resolve_min_cuda(image, group)
            if cuda_version:
                gpu["minCudaVersion"] = cuda_version
        body["gpu"] = gpu

    status, data = api.request("POST", "/pods", body=body, timeout=120)
    if 200 <= status < 300 and isinstance(data, dict):
        pod_id = data.get("id")
        if pod_id:
            return pod_id, "", ""
        return None, "FATAL", "pod create returned no id"
    return None, api.classify_error(status, data), api.error_detail(status, data)


def pod_state(pod_id: str) -> dict:
    """Return the relevant subset of pod state for decision-making.

    `status` is the real observed PodStatus enum (PROVISIONING / STARTING /
    RUNNING / EXITED / ERROR / TERMINATED) — unlike the CLI's
    `desiredStatus`, which was always RUNNING and could only ever detect
    terminal states.

    `ssh.direct` is null until the pod has a machine assignment and a public
    port for `22/tcp`. Runpod does not always allocate that port — the pod
    then shows only `ssh.proxy` in the console — so both endpoints are
    returned and the readiness poll accepts whichever answers.
    """
    status, data = api.request_with_retries("GET", f"/pods/{pod_id}", timeout=30)
    if not (200 <= status < 300) or not isinstance(data, dict):
        return {}
    ssh = data.get("ssh") or {}
    direct = ssh.get("direct") or {}
    proxy = ssh.get("proxy") or {}
    return {
        "status": data.get("status"),
        "ssh_ip": direct.get("host") or "",
        "ssh_port": int(direct.get("port") or 0),
        "proxy_host": proxy.get("host") or "",
        "proxy_port": int(proxy.get("port") or 0),
        "proxy_user": proxy.get("username") or "",
        "proxy_command": proxy.get("command") or "",
        "cuda_version": data.get("cudaVersion") or "",
        "cost": data.get("cost"),
        "data_center": data.get("dataCenterId") or "",
        "started_at": data.get("startedAt"),
        "raw": data,
    }


# ---------------------------------------------------------------------------
# Wait for the pod to become reachable
# ---------------------------------------------------------------------------


# PodStatus values that mean "we will never become RUNNING — stop polling".
_TERMINAL_STATUSES = {"EXITED", "ERROR", "TERMINATED"}


def _log_system_errors(pod_id: str, context: str) -> None:
    """Print host-side API log errors when the pod cannot become ready."""
    errors = system_log_errors(pod_id)
    if errors is None:
        log("system logs unavailable (no API key / request failed)", indent=2)
    elif not errors:
        log(f"system logs: no error markers ({context})", indent=2)
    else:
        log(f"system-log error markers ({context}):", indent=2)
        for line in errors:
            log(f"  {line}", indent=2)


def _print_stall_hint(pod_id: str, elapsed: int) -> None:
    """One-time hint for pods that sit with no SSH endpoint for too long.

    Leads with the stage from the system log, since `status` says `RUNNING`
    the whole time and tells the reader nothing. Falls back to pointing at
    the UI plus the most common root cause — Docker Hub rate-limiting an
    anonymous pull.
    """
    stage = pod_stage(pod_id)
    where = f" Runpod's system log says: {stage.label}." if stage else ""
    log(
        f"pod still has no SSH endpoint after {elapsed}s.{where} "
        "Most common cause is a slow or throttled image pull. "
        "Check the UI for pull progress: "
        f"https://www.runpod.io/console/pods/{pod_id}",
        indent=2,
    )
    log(
        "If you see 'toomanyrequests' in the UI logs, you've hit the "
        "Docker Hub pull rate limit — wait 6h, log in to a paid Docker "
        "Hub account, or reduce MAX_PARALLEL.",
        indent=2,
    )


def _ssh_endpoints(st: dict) -> list[tuple[str, SshEndpoint]]:
    """Reachable-SSH candidates for this pod, best first: (kind, endpoint).

    Direct comes first because it is a plain TCP hop to the container's sshd.
    The proxy adds a relay, is documented as carrying an interactive shell
    only, and rejects a connection with "Your SSH client doesn't support PTY"
    unless a terminal is allocated — so it carries the API's own invocation
    and a forced `-tt`. Endpoints are returned by value: every pod's proxy
    shares one address and differs only by username, so a pod must never be
    addressed by (host, port) alone.
    """
    out: list[tuple[str, SshEndpoint]] = []
    host, port = st.get("ssh_ip") or "", int(st.get("ssh_port") or 0)
    if host and port:
        out.append(("direct", SshEndpoint(host, port)))
    p_host, p_port = st.get("proxy_host") or "", int(st.get("proxy_port") or 0)
    if p_host and p_port and st.get("proxy_user"):
        out.append(("proxy", SshEndpoint(
            p_host, p_port, str(st["proxy_user"]),
            str(st.get("proxy_command") or ""), pty=True,
        )))
    return out


def _probe_ssh_endpoint(
    kind: str,
    endpoint: SshEndpoint,
    pod_status_value: object,
    elapsed: int,
    ssh_attempts: int,
    last_summary: Optional[tuple],
) -> tuple[Optional[tuple[str, str, SshEndpoint]], tuple, str]:
    """One SSH probe against an assigned endpoint. Returns:
        (outcome | None, summary_for_dedup, error)

    `outcome` is `("RUNNING", detail, endpoint)` when the probe succeeds;
    otherwise None — caller keeps polling. `summary_for_dedup` is the value
    the caller compares against `last_summary` to dedup the log line.
    """
    ok, err = ssh_probe(endpoint, timeout=8)
    summary = (pod_status_value, endpoint, ok)
    if summary != last_summary:
        log(
            f"t+{elapsed}s endpoint={endpoint.label} ({kind}) "
            f"ssh_probe={'OK' if ok else 'FAIL'} (#{ssh_attempts})"
            + (f" — {err}" if not ok and err else ""),
            indent=2,
        )
    if ok:
        return (
            "RUNNING",
            f"ssh probe succeeded after {elapsed}s "
            f"({ssh_attempts} attempts, {kind} endpoint {endpoint.label})",
            endpoint,
        ), summary, ""
    return None, summary, err


def _log_heartbeat(pod_id: str, elapsed: int, timeout: int, err: str) -> None:
    """Periodic proof of life while probes keep failing the same way.

    Probe lines are deduplicated, so a pod still pulling a large image would
    otherwise print nothing for many minutes and look hung. The stage comes
    from the system log because `status` reads RUNNING the whole time.
    """
    stage = pod_stage(pod_id)
    where = stage.label if stage is not None else "stage unknown"
    log(
        f"t+{elapsed}s still waiting for sshd ({where}; giving up at "
        f"t+{timeout}s)" + (f" — last probe: {err}" if err else ""),
        indent=2,
    )


def wait_for_running(
    pod_id: str, timeout: Optional[int] = None,
) -> tuple[str, str, Optional[SshEndpoint]]:
    """Returns (outcome, detail, endpoint). `endpoint` is the one that
    answered — direct or proxy — and None when nothing did. Outcome is one
    of:
        'RUNNING'   an SSH probe succeeded, so the container's sshd is up,
                    which means it has fully booted and we can trust it as
                    healthy. Every later check reuses this endpoint.
        'TERMINAL'  status reached EXITED / ERROR / TERMINATED.
        'TIMEOUT_INFRA'
                    CREATE_TIMEOUT passed and the evidence points away from
                    the image: no SSH endpoint was ever offered, or the
                    container had not started yet, or the container's own log
                    says sshd came up and nothing reached it anyway. A
                    scheduler/host/network verdict, not an image one.
        'TIMEOUT_UNREACHABLE'
                    The container was running, never announced sshd, and no
                    endpoint answered. Genuinely ambiguous — a wedged host
                    and an image whose sshd never starts look identical from
                    out here — so the caller must not call it either.

    SSH probing is the real health-check. We poll `GET /v2/pods/{id}` for
    either endpoint, then try `ssh <user>@host 'echo ready'` against each
    until one succeeds. A successful SSH means the container booted and sshd
    started — a much stronger signal than any status field.

    `status` in particular is NOT a readiness signal and not a progress one:
    Runpod reports `RUNNING` from the moment the pod is scheduled, while the
    image may still be downloading for another ten minutes. The container's
    own log stream is what separates "still pulling" from "running but
    unreachable", so it is consulted before any timeout is attributed.
    """
    timeout = timeout or config.CREATE_TIMEOUT
    start = time.time()
    deadline = start + timeout
    next_heartbeat = config.PROBE_HEARTBEAT_SEC
    last_summary: Optional[tuple] = None      # the "no endpoint yet" line
    last_summaries: dict[SshEndpoint, tuple] = {}       # one per endpoint
    last_err = ""
    last_status: Optional[str] = None
    ssh_attempts = 0
    endpoint_seen = False  # an endpoint was offered at least once
    stall_hinted = False  # one-time hint when pod has no ssh endpoint for a while

    while time.time() < deadline:
        st = pod_state(pod_id)
        if not st:
            time.sleep(config.POLL_INTERVAL)
            continue

        pod_status_value = st.get("status")
        host = st.get("ssh_ip") or ""
        port = st.get("ssh_port") or 0
        elapsed = int(time.time() - start)

        if pod_status_value != last_status:
            # Spelled out because RUNNING here does not mean "ready", and
            # reading it that way makes every later line confusing: Runpod
            # sets it at scheduling time, before the image is pulled.
            note = (
                " (scheduled; says nothing about the pull or sshd)"
                if pod_status_value == "RUNNING" and last_status is None
                else ""
            )
            log(f"t+{elapsed}s status: {pod_status_value}{note}", indent=2)
            last_status = pod_status_value

        if pod_status_value in _TERMINAL_STATUSES:
            _log_system_errors(pod_id, f"pod entered {pod_status_value}")
            return "TERMINAL", (
                f"pod entered {pod_status_value} after {elapsed}s"
            ), None

        endpoints = _ssh_endpoints(st)
        endpoint_seen = endpoint_seen or bool(endpoints)
        if endpoints:
            for kind, endpoint in endpoints:
                ssh_attempts += 1
                # Dedup per endpoint: two endpoints alternating would each
                # look like a change to a single shared `last_summary`, so a
                # stuck pod would log every probe instead of just the first.
                outcome, last_summaries[endpoint], err = _probe_ssh_endpoint(
                    kind, endpoint, pod_status_value, elapsed,
                    ssh_attempts, last_summaries.get(endpoint),
                )
                if outcome is not None:
                    return outcome
                last_err = err or last_err
            if config.PROBE_HEARTBEAT_SEC and elapsed >= next_heartbeat:
                _log_heartbeat(pod_id, elapsed, timeout, last_err)
                next_heartbeat = elapsed + config.PROBE_HEARTBEAT_SEC
        else:
            summary = (pod_status_value, host, port, False)
            if summary != last_summary:
                log(
                    f"t+{elapsed}s status={pod_status_value!r} "
                    "no ssh endpoint assigned yet (neither direct nor proxy)",
                    indent=2,
                )
                last_summary = summary
            if elapsed >= config.STALL_HINT_AFTER and not stall_hinted:
                _print_stall_hint(pod_id, elapsed)
                _log_system_errors(pod_id, f"stalled {elapsed}s")
                stall_hinted = True

        time.sleep(config.POLL_INTERVAL)

    _log_system_errors(pod_id, f"timeout after {timeout}s")
    return _classify_timeout(pod_id, endpoint_seen, ssh_attempts, timeout)


def _classify_timeout(
    pod_id: str, endpoint_seen: bool, ssh_attempts: int,
    timeout: Optional[int] = None,
) -> tuple[str, str, Optional[SshEndpoint]]:
    """Decide who a readiness timeout belongs to, worst-evidence-first.

    Two independent sources, because either can be unavailable and because
    they answer different questions. Runpod's system log says whether the
    image even finished downloading; the container's own log says whether the
    entrypoint got as far as starting sshd. `status` answers neither — it
    reads `RUNNING` from scheduling time onward.

    Anything that is provably not the image's doing becomes TIMEOUT_INFRA, so
    it retries elsewhere instead of failing a release.
    """
    timeout = timeout or config.CREATE_TIMEOUT
    if not endpoint_seen:
        return "TIMEOUT_INFRA", (
            f"RunPod never offered an SSH endpoint in "
            f"{timeout}s — the pod never became addressable. "
            "Likely causes: (1) slow/throttled image pull, (2) Docker Hub "
            "rate limit if many parallel pulls of the same image, (3) host "
            "scheduling delay on a saturated DC — see system-log error "
            "markers above (if any)"
        ), None

    stage = pod_stage(pod_id)
    if stage is not None and not stage.container_started:
        return "TIMEOUT_INFRA", (
            f"after {timeout}s RunPod's system log still says "
            f"'{stage.label}', so the container was never handed the image. "
            "Not a verdict on the image: raise CREATE_TIMEOUT (a 30-50GB "
            "base can need 15 minutes) or add registry auth to avoid Docker "
            "Hub throttling"
        ), None

    progress = container_progress(pod_id)
    if progress is not None and progress.sshd_up:
        return "TIMEOUT_INFRA", (
            f"the container's own log says it brought sshd up, yet no "
            f"endpoint answered in {timeout}s ({ssh_attempts} "
            "probes, direct and proxy) — the image did its part and RunPod "
            "never provided a working path to it (no public port for 22/tcp, "
            "or a proxy route that stayed broken). A host verdict"
        ), None
    if progress is not None and not progress.started:
        return "TIMEOUT_INFRA", (
            f"an SSH endpoint was assigned but the container had still not "
            f"logged a single line after {timeout}s, so it had "
            "not started — almost certainly still being pulled"
        ), None
    if progress is None and stage is None:
        return "TIMEOUT_UNREACHABLE", (
            f"an SSH endpoint was assigned but never answered in "
            f"{timeout}s ({ssh_attempts} probes), and neither "
            "log stream could be reached to tell how far the pod got — "
            "nothing about this image was verified"
        ), None
    return "TIMEOUT_UNREACHABLE", (
        f"the container started but never announced sshd, and no endpoint "
        f"answered in {timeout}s ({ssh_attempts} probes, "
        "direct and proxy) — either the host is wedged or the entrypoint "
        "never got as far as starting SSH"
    ), None
