"""Per-image test orchestration.

Two functions, both called from `test_images.py:main`:

  * test_pair(image, instance, group) — one create-attempt against one GPU
    type. Owns retry-on-transient and the FAIL / UNAVAILABLE / STUCK /
    UNVERIFIED / CREATE_FAIL classification of a single pod's lifecycle.

  * test_image(image, instances, group) — iterate test_pair across all
    candidate instance types until something settles. Returns the final
    PASS / FAIL / UNVERIFIED / SKIP outcome plus the instance it landed on.
"""

from __future__ import annotations

import binascii
import fnmatch
import os
import re
import tarfile
import threading
import time
from typing import Optional

from . import api, config, spend
from .checks import (
    REVOKED_CA_NAMES,
    SshEndpoint,
    autoresearch_check_command,
    blender_check_command,
    blender_collect_command,
    burn_check_command,
    ray_check_command,
    ca_certs_check_command,
    container_startup_failure,
    cuda_check_command,
    dcgm_exporter_check_command,
    dump_pod_logs,
    fetch_pod_cuda_version,
    host_incompatibility,
    host_start_failure,
    jupyter_origin_diag_command,
    pid1_start_ticks,
    pip_check_command,
    python_path_check_command,
    python_tls_check_command,
    run_cuda_check,
    run_jupyter_check,
    run_jupyter_origin_check,
    run_jupyter_proxy_check,
    run_jupyter_static_check,
    run_port_check,
    run_port_proxy_check,
    run_simple_check,
    save_blender_frames,
    scan_pod_logs_for_errors,
    ssh_probe,
    uv_check_command,
    virtualenv_check_command,
)
from .vllm import (
    check_vllm_auth,
    check_vllm_completion,
    probe_vllm_alive,
    wait_for_vllm,
)
from .comfyui import (
    auth_headers as comfyui_auth_headers,
    check_comfyui_refuses_anonymous,
    check_filebrowser_requires_password,
    probe_comfyui_alive,
    run_comfyui_check,
    run_comfyui_manager_check,
    CIVICOMFY_UNVERIFIED,
    MANAGER_UNVERIFIED,
)
from .instances import detect_cuda_version, resolve_gpu_id
from .log import log, set_worker_context
from .pod import (
    cleanup_pod,
    create_pod,
    pod_state,
    register_pod,
    wait_for_running,
)


_Outcome = tuple[str, str]

# test_pair records the host's CUDA version here instead of returning it, so
# the ~15 outcome returns in that function keep their 2-tuple shape.
# test_image reads it on the same thread right after test_pair returns.
# Stored bare ('13.0') — the 'CUDA ' prefix is added at render time so the
# JSON report can carry the raw value.
_thread_local = threading.local()


def _set_host_cuda(version: str) -> None:
    _thread_local.host_cuda = version


def _host_cuda_now() -> str:
    """The host CUDA version recorded for this thread's current attempt."""
    return getattr(_thread_local, "host_cuda", "") or ""


def _take_host_cuda() -> str:
    """Read and clear the version left by the last test_pair on this thread."""
    version = getattr(_thread_local, "host_cuda", "") or ""
    _thread_local.host_cuda = ""
    return version


# What each pod attempt actually checked, for reports that must say what a
# run covered (the single-pod fallback for cluster images). Worker threads
# run attempts in parallel, so the in-flight list is thread-local and the
# finished record is published under a lock.
_attempt = threading.local()
_POD_RUNS_LOCK = threading.Lock()
# (image, group) -> {"instance", "pod_id", "host_cuda", "steps"} of the last
# attempt that created a pod. steps: [(check label, "ok" | "FAIL")] in order.
POD_RUNS: dict[tuple[str, str], dict] = {}


def _record_step(label: str, outcome: Optional[_Outcome]) -> None:
    steps = getattr(_attempt, "steps", None)
    if steps is not None:
        steps.append((label, "ok" if outcome is None else "FAIL"))


def pod_run(image: str, group: str) -> Optional[dict]:
    with _POD_RUNS_LOCK:
        return POD_RUNS.get((image, group))


def _log_attempt_header(
    image: str, instance: str, group: str, cuda_pin: str = "",
    cloud: str = "",
) -> tuple[bool, str]:
    """Log the per-attempt header line and resolve the gpu_id.

    Returns (is_cpu, gpu_id). CPU attempts get an empty gpu_id since
    CPU pods carry a `cpu` block instead of a `gpu` one, so no gpu_id.
    Per-candidate (cloud_type, data_center_ids) is looked up separately
    by the caller via `config.cpu_candidate_for(instance)`."""
    if config.is_cpu_instance(instance):
        candidate = config.cpu_candidate_for(instance)
        dc_note = (
            f", --data-center-ids {candidate.data_center_ids}"
            if candidate.data_center_ids
            else ""
        )
        log(
            f"attempt: CPU pod '{instance}' "
            f"(--cloud-type {candidate.cloud_type}{dc_note})",
            indent=1,
        )
        return True, ""
    gpu_id = resolve_gpu_id(instance)
    if cuda_pin:
        cuda_note = f", cuda-pinned={cuda_pin}"
    else:
        # Same precedence as create_pod: explicit request wins, tag is fallback.
        cuda = config.GROUP_MIN_CUDA.get(group) or detect_cuda_version(image)
        cuda_note = f", min-cuda={cuda}" if cuda else ""
    cloud_note = f", cloud={cloud}" if cloud and len(config.CLOUD_TYPES) > 1 else ""
    log(
        f"attempt: instance='{instance}' (--gpu-id '{gpu_id}')"
        f"{cuda_note}{cloud_note}",
        indent=1,
    )
    return False, gpu_id


def _create_pod_with_retries(
    image: str, instance: str, gpu_id: str, is_cpu: bool, group: str,
    cuda_pin: str = "", cloud: str = "",
) -> tuple[Optional[str], str, str]:
    """Drive `create_pod` through the transient-error retry budget.

    Returns (pod_id, early_outcome, detail):
      - on success     -> (pod_id, "", "")
      - on UNAVAILABLE -> (None, "UNAVAILABLE", "")  # capacity, try next instance
      - on CREATE_FAIL -> (None, "CREATE_FAIL", error)  # non-transient orchestrator
                                                        # error, another GPU won't help

    Transient errors (5xx, "something went wrong", 502/503/504) often happen
    when several workers race for the same scarce GPU at the same instant.
    We back off and retry a few times before falling through to CREATE_FAIL.
    """
    # CPU candidate (cloud_type, data_center_ids) is encoded in the
    # instance label (see config.CPU_CANDIDATES). GPU jobs carry the tier
    # they were planned against, since a multi-tier sweep runs both from one
    # pool and the global config.CLOUD_TYPE no longer identifies either.
    cpu_candidate = (
        config.cpu_candidate_for(instance) if is_cpu else None
    )
    cloud_override = (
        cpu_candidate.cloud_type if cpu_candidate else (cloud or None)
    )
    dc_ids = cpu_candidate.data_center_ids if cpu_candidate else ""
    raw = ""
    for attempt in range(1, config.CREATE_RETRIES + 1):
        # New name on each attempt — Runpod may keep a server-side record
        # of rejected names briefly, and unique names also make logs
        # unambiguous.
        name = (
            f"smoketest-{int(time.time())}-"
            f"{threading.get_ident() % 10000:04d}-{attempt}"
        )
        if config.POD_NAME_SUFFIX:
            name += f"-{config.POD_NAME_SUFFIX}"
        test_ports = [port for port, _path in config.GROUP_TEST_PORTS.get(group) or []]
        if config.GROUP_TEST_COMFYUI.get(group, False):
            test_ports += [config.COMFYUI_PORT, config.FILEBROWSER_PORT]
        if config.GROUP_TEST_VLLM.get(group, False):
            test_ports.append(config.VLLM_PORT)
        pod_id, kind, raw = create_pod(
            image, gpu_id, name,
            compute_type="CPU" if is_cpu else "GPU",
            group=group,
            test_jupyter=config.GROUP_TEST_JUPYTER.get(group, False),
            test_ports=test_ports,
            cloud_type=cloud_override,
            data_center_ids=dc_ids,
            allowed_cuda_versions=[cuda_pin] if cuda_pin else None,
        )
        if pod_id:
            return pod_id, "", ""
        if kind == "UNAVAILABLE":
            log(f"instance unavailable, will try next ({raw[:120]})", indent=2)
            return None, "UNAVAILABLE", (
                ACCOUNT_GPU_QUOTA_NOTE if api.is_account_gpu_quota(raw) else ""
            )
        if kind == "TRANSIENT" and attempt < config.CREATE_RETRIES:
            backoff = config.CREATE_RETRY_BACKOFF * attempt
            log(
                f"transient pod-create error ({raw[:120]}), "
                f"retry {attempt}/{config.CREATE_RETRIES - 1} in {backoff}s",
                indent=2,
            )
            time.sleep(backoff)
            continue
        log(f"pod create failed: {raw[:400]}", indent=2)
        return None, "CREATE_FAIL", f"pod create failed: {raw[:200].strip()}"

    # Theoretically unreachable: the loop body returns on every path. This
    # tail return only fires if a future edit breaks that invariant — keep
    # it so the function still classifies cleanly instead of returning None.
    log(
        f"pod create failed after {config.CREATE_RETRIES} attempts: {raw[:200]}",
        indent=2,
    )
    return None, "CREATE_FAIL", (
        f"pod create failed after {config.CREATE_RETRIES} attempts: "
        f"{raw[:200].strip()}"
    )


def _over_candidates(count: int) -> str:
    """Suffix naming how many candidates were tried, or '' for exactly one.

    With a CUDA axis or check_all_gpu every job carries a single candidate,
    and "no capacity on any of 1 candidate instance type(s)" reads like a
    bug. Saying nothing is right there: the row already names the GPU.
    """
    if count <= 1:
        return ""
    return f" on any of {count} candidate instance types"


# SKIP note when the account's GPU cap, not Runpod's stock, kept every
# candidate from starting; the summary makes that fatal on the release gates.
ACCOUNT_GPU_QUOTA_NOTE = "account GPU quota reached"

# Prefix of the UNVERIFIED note for a container the host could not start, so
# the summary can single these out: a refused pull can also be permanent.
HOST_START_FAILURE_NOTE = "host could not start the container"


_REGISTRY_REFUSED_RE = re.compile(
    r"unauthorized to use image|access token has insufficient scopes", re.I,
)


def _host_start_outcome(state: str, diagnostics) -> Optional[_Outcome]:
    """UNVERIFIED for a container the host could not start, FAIL for a
    missing registry credential, None when the image itself is to blame.

    Only a container that never wrote a line of its own counts, and only if
    no image fault was logged after the host's error: an earlier refused pull
    must not hide an entrypoint that later failed to execute."""
    lines = diagnostics.sys_lines
    hits = [i for i, line in enumerate(lines) if host_start_failure([line])]
    if not hits or diagnostics.container_lines:
        return None
    if container_startup_failure(lines[hits[-1] + 1:]):
        return None
    cause = host_start_failure([lines[hits[-1]]])
    if _REGISTRY_REFUSED_RE.search(cause) and not config.REGISTRY_AUTH_ID:
        # Private -dev images need registry auth on the pod; without it every
        # host refuses the pull, so retrying cannot help.
        log(f"{state.lower()} -- image pull refused and no registry auth is "
            "configured -- FAIL", indent=2)
        return "FAIL", (
            f"image pull refused and the pod has no registry auth "
            f"(set registry-auth-name for private images): {cause}"
        )
    log(
        f"{state.lower()} -- host could not start the container "
        f"({cause}) -- UNVERIFIED (trying next instance type)",
        indent=2,
    )
    return "UNVERIFIED", f"{HOST_START_FAILURE_NOTE}: {cause}"


def _classify_non_running(
    state: str, detail: str, pod_id: str, image: str,
) -> _Outcome:
    """Map a non-RUNNING terminal state to FAIL, STUCK or UNVERIFIED.

    The log dump comes first, because two deterministic image faults are
    invisible from the outside — they produce no SSH, no RUNNING and no
    terminal status, exactly like a slow host — and neither is fixed by
    trying another GPU:

      * the container-init rejection from the NVIDIA prestart hook, and
      * a container that could not start at all (unexecutable entrypoint,
        wrong architecture, OOM before sshd).

    Only once both are ruled out does the timeout get split by how far the
    pod actually got:

      * the pod never got far enough to be judged -> STUCK. Either no SSH
        endpoint was ever offered, or the container had not emitted a single
        log line, meaning the image was still being pulled. `status` is no
        help in telling that apart: Runpod reports RUNNING from scheduling
        time onward, long before the pull finishes.
      * the container was demonstrably running and still nothing answered
        -> UNVERIFIED. A wedged host and an image whose sshd never starts
        are indistinguishable from here, so this is reported as "could not
        tell" rather than guessed either way. Collapsing it into STUCK is
        what let a broken image read as a capacity gap and keep CI green.

    Anything else (EXITED, TERMINATED, FAILED, RUNNING-then-died) is a
    container problem — the image is broken and another GPU won't help.

    Checked before all of that: a start failure the host caused (registry
    token refused for the image, host out of kernel keyrings) is UNVERIFIED,
    so it reaches another host or a retry round — see _host_start_outcome."""
    diagnostics = dump_pod_logs(pod_id, image)
    host_outcome = _host_start_outcome(state, diagnostics)
    if host_outcome:
        return host_outcome
    blocker = host_incompatibility(diagnostics.sys_errors)
    if blocker:
        log(
            f"{state.lower()} -- container init rejected the image "
            f"({blocker}) -- FAIL (deterministic; not retrying other "
            "instance types)",
            indent=2,
        )
        return "FAIL", f"container init rejected the image: {blocker}"
    # Both streams: a container that could not be created never wrote a
    # line of its own, so its only trace is in Runpod's system log.
    startup = container_startup_failure(
        diagnostics.sys_lines + diagnostics.container_lines
    )
    if startup:
        log(
            f"{state.lower()} -- container failed to start ({startup}) "
            "-- FAIL (deterministic; not retrying other instance types)",
            indent=2,
        )
        return "FAIL", f"container failed to start: {startup}"
    if state == "TIMEOUT_INFRA":
        log(
            f"{state.lower()} -- {detail} -- STUCK (trying next instance type)",
            indent=2,
        )
        return "STUCK", ""
    if state == "TIMEOUT_UNREACHABLE":
        log(
            f"{state.lower()} -- {detail} -- UNVERIFIED (trying next "
            "instance type; not counted as either pass or capacity gap)",
            indent=2,
        )
        return "UNVERIFIED", detail
    log(f"{state.lower()} -- {detail} -- FAIL", indent=2)
    return "FAIL", f"pod entered {state} state: {detail}"


_NO_KERNEL_IMAGE = "no kernel image is available for execution on the device"
_DEVICE_NAME_RE = re.compile(r"dev0='([^']+)'")


def _normalize_gpu(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower().replace("nvidia", "").replace("geforce", ""))


def _landed_on_other_gpu(instance: str, output: str) -> str:
    """The GPU the pod got, when Runpod placed it on a different model than
    the one requested; '' otherwise."""
    match = _DEVICE_NAME_RE.search(output)
    if not (instance and match):
        return ""
    wanted = _normalize_gpu(resolve_gpu_id(instance))
    got = match.group(1)
    return "" if wanted and wanted in _normalize_gpu(got) else got


def _excluded_for_group(group: str, device: str) -> bool:
    """Is `device` (the driver's name) a GPU this group's images are kept off
    via exclude_instances? Patterns are on catalog display names, so the
    driver name is mapped back through the catalog first."""
    patterns = [p.lower() for p in config.GROUP_EXCLUDE_INSTANCES.get(group, [])]
    if not patterns:
        return False
    got = _normalize_gpu(device)
    names = [
        display for display, gpu_id in config.GPU_ID_MAP.items()
        if _normalize_gpu(gpu_id) and _normalize_gpu(gpu_id) in got
    ] or [re.sub(r"^(?:NVIDIA\s+)?(?:GeForce\s+)?", "", device)]
    return any(
        fnmatch.fnmatchcase(name.lower(), p) for name in names for p in patterns
    )


def _run_cuda_step(
    endpoint: SshEndpoint, image: str, group: str, pod_id: str,
    instance: str = "",
) -> Optional[_Outcome]:
    """Per-group CUDA/GPU functional check — the real "does this image
    actually work" gate, distinct from "did it boot". Returns the FAIL
    outcome on a broken image, None if the check was skipped (no SSH /
    no check command for this image) or passed."""
    torch_packages = config.GROUP_TEST_TORCH_PACKAGES.get(group, False)
    if not (endpoint and cuda_check_command(image, torch_packages)):
        return None
    log(f"running GPU/CUDA functional check for group '{group}'...", indent=2)
    ok, output = run_cuda_check(endpoint, image, torch_packages)
    for line in (output or "").splitlines():
        log(f"  {line}", indent=2)
    if not ok:
        # CI asked for an RTX 3090 and got an RTX PRO 4500 Blackwell, which a
        # cu129 torch image is deliberately kept off. Only then is the verdict
        # about a GPU the test never meant to cover; on a GPU the image is
        # supposed to support, missing kernels stay a FAIL.
        other = (
            _landed_on_other_gpu(instance, output)
            if _NO_KERNEL_IMAGE in (output or "") else ""
        )
        if other and _excluded_for_group(group, other):
            detail = (
                f"requested {instance} but Runpod placed the pod on {other}, "
                "a GPU exclude_instances keeps this image off"
            )
            log(f"cuda check: {detail} -- UNVERIFIED (trying next instance type)", indent=2)
            return "UNVERIFIED", detail
        log("cuda check FAILED -- image broken", indent=2)
        dump_pod_logs(pod_id, image)
        return "FAIL", "CUDA/GPU functional check failed"
    log("cuda check passed", indent=2)
    return None


_HYGIENE_TIMEOUT = 180            # default per-check SSH timeout
_AUTORESEARCH_TIMEOUT = 600       # train.py compiles for real, so give it room
_BURN_TIMEOUT = 300               # cubecl JIT-compiles the kernels on first use
_BLENDER_TIMEOUT = 600            # Blender UI start, OptiX kernel load, three renders
_RAY_TIMEOUT = 300                # ray start + a GPU task + the metrics agent


def _hygiene_checks(group: str) -> list[tuple[str, str, int]]:
    """(label, command, timeout) for each hygiene check the group opted into,
    in the order they run. Cheap, deterministic checks first so a broken pin is
    reported before anything spends time on the network."""
    revoked = tuple(
        config.GROUP_REVOKED_CA_NAMES.get(group) or REVOKED_CA_NAMES
    )
    checks: list[tuple[str, str, int]] = []
    if config.GROUP_TEST_PIP_CHECK.get(group, False):
        allowed = tuple(config.GROUP_PIP_CHECK_ALLOW.get(group, ()))
        checks.append(
            ("pip check", pip_check_command(allowed), _HYGIENE_TIMEOUT)
        )
    if config.GROUP_TEST_VIRTUALENV.get(group, False):
        checks.append(
            ("virtualenv", virtualenv_check_command(), _HYGIENE_TIMEOUT)
        )
    if config.GROUP_TEST_PYTHON_PATH.get(group, False):
        checks.append(
            ("python path", python_path_check_command(), _HYGIENE_TIMEOUT)
        )
    if config.GROUP_TEST_UV.get(group, False):
        checks.append(("uv", uv_check_command(), _HYGIENE_TIMEOUT))
    if config.GROUP_TEST_CA_CERTS.get(group, False):
        checks.append((
            "CA trust store",
            ca_certs_check_command(
                revoked, config.GROUP_MIN_CA_CERTS_VER.get(group, ""),
            ),
            _HYGIENE_TIMEOUT,
        ))
    if config.GROUP_TEST_PYTHON_TLS.get(group, False):
        checks.append((
            "certifi / python TLS",
            python_tls_check_command(
                revoked, config.GROUP_PYTHON_TLS_VENV.get(group, ""),
            ),
            _HYGIENE_TIMEOUT,
        ))
    if config.GROUP_TEST_DCGM_EXPORTER.get(group, False):
        checks.append((
            "dcgm-exporter",
            dcgm_exporter_check_command(),
            _HYGIENE_TIMEOUT,
        ))
    if config.GROUP_TEST_AUTORESEARCH.get(group, False):
        checks.append((
            "autoresearch train.py",
            autoresearch_check_command(),
            _AUTORESEARCH_TIMEOUT,
        ))
    if config.GROUP_TEST_BURN.get(group, False):
        checks.append(("Burn starter", burn_check_command(), _BURN_TIMEOUT))
    if config.GROUP_TEST_BLENDER.get(group, False):
        checks.append(("Blender", blender_check_command(), _BLENDER_TIMEOUT))
    if config.GROUP_TEST_RAY.get(group, False):
        checks.append(("Ray GPU", ray_check_command(), _RAY_TIMEOUT))
    return checks


def _run_hygiene_steps(
    endpoint: SshEndpoint, pod_id: str, image: str, group: str,
) -> Optional[_Outcome]:
    """Opt-in image hygiene checks (`test_pip_check`, `test_ca_certs`,
    `test_python_tls`, `test_uv`, `test_virtualenv`, `test_dcgm_exporter`,
    `test_autoresearch`, `test_burn`, `test_blender`, `test_python_path`).

    Runs after the CUDA gate — these answer "is the image put together
    correctly", which is only worth asking once the image boots and its
    GPU stack works. All of them are stopped at the first failure so the
    log ends on the thing that broke."""
    checks = _hygiene_checks(group)
    if not (endpoint and checks):
        return None
    for label, command, timeout in checks:
        log(f"running {label} check for group '{group}'...", indent=2)
        ok, output = run_simple_check(endpoint, command, timeout=timeout)
        for line in (output or "").splitlines():
            log(f"  {line}", indent=2)
        if label == "Blender" and config.BLENDER_SAVE_DIR:
            _save_blender_frames(endpoint, pod_id)
        if not ok:
            log(f"{label} check FAILED", indent=2)
            _record_step(label, ("FAIL", ""))
            dump_pod_logs(pod_id, image)
            return "FAIL", f"{label} check failed"
        _record_step(label, None)
        log(f"{label} check passed", indent=2)
    return None


def _save_blender_frames(endpoint: SshEndpoint, pod_id: str) -> None:
    """Fetch what the Blender check rendered, whether it passed or not: a
    failure is when the frames are wanted. The base64 tarball goes to disk,
    not to the log, and nothing here can fail the check."""
    save_dir = os.path.join(config.BLENDER_SAVE_DIR, pod_id)
    _, output = run_simple_check(endpoint, blender_collect_command(), timeout=120)
    try:
        saved = save_blender_frames(output, save_dir)
    except (binascii.Error, tarfile.TarError, OSError) as exc:
        log(f"could not save the Blender frames: {exc}", indent=2)
        return
    log(f"saved {len(saved)} Blender frame(s) to {save_dir}: {', '.join(saved) or '-'}", indent=2)


def _run_jupyter_steps(
    endpoint: SshEndpoint, pod_id: str, image: str, group: str,
) -> Optional[_Outcome]:
    """Jupyter checks: only when the group opted in via `test_jupyter`.

    Checks the public proxy first — the end-user path. SSH only diagnoses
    a proxy failure, so a healthy public endpoint avoids redundant work."""
    if not (endpoint and config.GROUP_TEST_JUPYTER.get(group, False)):
        return None

    log(
        f"running Jupyter Lab check (public proxy) for pod {pod_id}...",
        indent=2,
    )
    ok, output = run_jupyter_proxy_check(pod_id)
    for line in (output or "").splitlines():
        log(f"  {line}", indent=2)
    if ok:
        log("jupyter check (public proxy) passed — in-pod check skipped", indent=2)
        ok, output = run_jupyter_static_check(pod_id)
        for line in (output or "").splitlines():
            log(f"  {line}", indent=2)
        if not ok:
            log("jupyter static asset check FAILED", indent=2)
            dump_pod_logs(pod_id, image)
            return "FAIL", "Jupyter serving 500s for static assets (blank Lab UI)"
        log("jupyter static asset check passed", indent=2)
        ok, output = run_jupyter_origin_check(pod_id)
        for line in (output or "").splitlines():
            log(f"  {line}", indent=2)
        if ok:
            log("jupyter origin check passed", indent=2)
            return None
        log("jupyter origin check FAILED", indent=2)
        _, diag = run_simple_check(endpoint, jupyter_origin_diag_command(), timeout=30)
        for line in (diag or "").splitlines():
            log(f"  {line}", indent=2)
        dump_pod_logs(pod_id, image)
        return "FAIL", "Jupyter origin allow list wrong (kernels/terminals break)"

    log(
        "jupyter check (public proxy) FAILED — running in-pod check "
        "to diagnose...",
        indent=2,
    )
    ok, output = run_jupyter_check(endpoint)
    for line in (output or "").splitlines():
        log(f"  {line}", indent=2)
    if ok:
        log(
            "in-pod check passed -> Jupyter is up but unreachable via "
            "proxy — port likely not exposed as 8888/http",
            indent=2,
        )
        dump_pod_logs(pod_id, image)
        return "FAIL", "Jupyter reachable in-pod but not via proxy"
    log("in-pod check FAILED too -> JupyterLab did not start", indent=2)
    dump_pod_logs(pod_id, image)
    return "FAIL", "Jupyter Lab not running (proxy + in-pod failed)"


def _check_port_proxy_first(
    endpoint: SshEndpoint, pod_id: str, test_port: int, label: str,
    path: str = "/", headers: Optional[dict] = None,
) -> Optional[_Outcome]:
    """Check public reachability first; use SSH only to diagnose failure."""
    log(
        f"running {label} check (public proxy) for pod {pod_id}...",
        indent=2,
    )
    ok, output = run_port_proxy_check(pod_id, test_port, path, headers=headers)
    for line in output.splitlines():
        log(f"  {line}", indent=2)
    if ok:
        log(f"{label} check (public proxy) passed — in-pod check skipped", indent=2)
        return None

    log(
        f"{label} check (public proxy) FAILED — running in-pod check "
        "to diagnose...",
        indent=2,
    )
    ok, detail = run_port_check(
        endpoint, test_port, on_line=lambda line: log(f"  {line}", indent=2),
        path=path,
    )
    if ok:
        failure = f"{label}: reachable in-pod but not via proxy"
    else:
        failure = f"{label}: service not responding (proxy + in-pod)"
        if detail:
            failure += f" — {detail}"
    log(f"{failure} -- FAIL", indent=2)
    return "FAIL", failure


def _run_port_steps(
    endpoint: SshEndpoint, pod_id: str, image: str, group: str,
) -> Optional[_Outcome]:
    """Run each generic `test_ports` check."""
    for test_port, test_path in config.GROUP_TEST_PORTS.get(group) or []:
        label = f"port {test_port}" + (test_path if test_path != "/" else "")
        outcome = _check_port_proxy_first(
            endpoint, pod_id, test_port, label, path=test_path,
        )
        if outcome is not None:
            dump_pod_logs(pod_id, image)
            return outcome
    return None


def _run_comfyui_steps(
    endpoint: SshEndpoint, pod_id: str, image: str, group: str,
) -> Optional[_Outcome]:
    """Run the labelled ComfyUI proxy-first reachability smoke."""
    if not (endpoint and config.GROUP_TEST_COMFYUI.get(group, False)):
        return None
    outcome = _check_port_proxy_first(
        endpoint, pod_id, config.COMFYUI_PORT, "ComfyUI reachability",
        headers=comfyui_auth_headers(),
    )
    if outcome is not None:
        dump_pod_logs(pod_id, image)
        return outcome

    ok, detail = check_comfyui_refuses_anonymous(pod_id)
    log(f"ComfyUI password check: {detail}", indent=2)
    if not ok:
        dump_pod_logs(pod_id, image)
        return "FAIL", f"ComfyUI answered without its password: {detail[:160]}"

    ok, detail = check_filebrowser_requires_password(pod_id)
    log(f"FileBrowser password check: {detail}", indent=2)
    if not ok:
        dump_pod_logs(pod_id, image)
        return "FAIL", f"FileBrowser password check failed: {detail[:160]}"

    if config.GROUP_TEST_COMFYUI_FUNCTIONAL.get(group, False):
        log("running ComfyUI functional check (via proxy)...", indent=2)
        ok, detail = run_comfyui_check(
            pod_id,
            on_line=lambda line: log(f"  {line}", indent=2),
            save_dir=config.COMFYUI_SAVE_DIR,
            tag=pod_id,
        )
        if ok:
            log("ComfyUI functional check passed", indent=2)
        elif detail.startswith(CIVICOMFY_UNVERIFIED):
            # Civitai stayed down or rate limited; that is not a verdict on
            # the image, so let the next instance try.
            log(f"ComfyUI functional check UNVERIFIED -- {detail}", indent=2)
            return "UNVERIFIED", f"ComfyUI functional check: {detail[:160]}"
        else:
            log(f"ComfyUI functional check FAILED -- {detail}", indent=2)
            dump_pod_logs(pod_id, image)
            return "FAIL", f"ComfyUI functional check failed: {detail[:160]}"

    if config.GROUP_TEST_COMFYUI_MANAGER.get(group, False):
        # Runs last: it reboots ComfyUI, so any functional check above must
        # already have generated its image.
        log("running ComfyUI-Manager install check (via proxy)...", indent=2)
        ok, detail = run_comfyui_manager_check(
            pod_id,
            on_line=lambda line: log(f"  {line}", indent=2),
        )
        if ok:
            log("ComfyUI-Manager install check passed", indent=2)
        elif detail.startswith(MANAGER_UNVERIFIED):
            # The pod or the ComfyUI registry stopped answering. That is not a
            # verdict on the image, so let the next instance try.
            log(f"ComfyUI-Manager install check UNVERIFIED -- {detail}", indent=2)
            dump_pod_logs(pod_id, image)
            return "UNVERIFIED", f"ComfyUI-Manager install check: {detail[:160]}"
        else:
            log(f"ComfyUI-Manager install check FAILED -- {detail}", indent=2)
            dump_pod_logs(pod_id, image)
            return "FAIL", f"ComfyUI-Manager install check failed: {detail[:160]}"

    return None


def _run_vllm_steps(
    pod_id: str, image: str, group: str,
) -> Optional[_Outcome]:
    """runpod/vllm-openai: wait for the model, then check the auth gate and
    one completion through the public proxy."""
    if not config.GROUP_TEST_VLLM.get(group, False):
        return None
    def on_line(line: str) -> None:
        log(f"  {line}", indent=2)

    log(f"waiting for vLLM on :{config.VLLM_PORT} (public proxy)...", indent=2)
    for label, step in (
        ("vLLM did not come up", wait_for_vllm),
        ("vLLM auth gate", check_vllm_auth),
        ("vLLM completion", check_vllm_completion),
    ):
        ok, detail = step(pod_id, on_line)
        if not ok:
            log(f"{label} FAILED -- {detail}", indent=2)
            dump_pod_logs(pod_id, image)
            return "FAIL", f"{label}: {detail[:160]}"
    log("vLLM auth gate and completion passed", indent=2)
    return None


def _run_log_scan_step(
    pod_id: str, image: str, tail: int = 0,
) -> Optional[_Outcome]:
    """Scan the REST API container-log backfill for boot error markers."""
    if not config.LOG_ERROR_SCAN:
        return None
    log("scanning container logs for error markers (via API)...", indent=2)
    ok, report = scan_pod_logs_for_errors(pod_id, tail=tail)
    for line in report.splitlines():
        log(f"  {line}", indent=2)
    if ok:
        log("log scan passed", indent=2)
        return None

    if report.startswith("log scan UNVERIFIED"):
        if "0 log lines" not in report:
            # Every fetch failed: the log API being down says nothing about
            # the image.
            detail = "log scan unverified — log API fetch failed"
            log(f"{detail} -- UNVERIFIED", indent=2)
            return "UNVERIFIED", detail
        # The API answered and the container had printed nothing, which no
        # supported image does.
        detail = "log scan unverified — log API returned no container logs"
    else:
        detail = "error markers found in container logs"
    log(f"log scan FAILED -- {detail}", indent=2)
    dump_pod_logs(pod_id, image)
    return "FAIL", detail


def _run_dwell_step(
    endpoint: SshEndpoint, pod_id: str, image: str,
) -> Optional[_Outcome]:
    """Brief dwell to catch containers that boot, accept SSH, then crash.
    Most real images hit this in the first ~30s if they're going to crash.
    Returns FAIL outcome on a post-boot crash, None on skip / pass.

    Re-probes the endpoint that answered readiness rather than re-reading
    `ssh.direct`: a proxy-only pod has no direct endpoint to re-read, and
    would silently skip the dwell check.
    """
    if config.DWELL_SEC <= 0 or not endpoint:
        return None
    started = pid1_start_ticks(endpoint)
    log(f"dwelling {config.DWELL_SEC}s and re-probing SSH...", indent=2)
    time.sleep(config.DWELL_SEC)
    attempts = config.DWELL_PROBE_ATTEMPTS
    for attempt in range(1, attempts + 1):
        ok, err = ssh_probe(endpoint, timeout=8)
        if ok:
            # Re-probes can reach a container that crashed and came back.
            restarted = pid1_start_ticks(endpoint)
            if started and restarted and restarted != started:
                log("container restarted during the dwell (PID 1 is new) -- FAIL", indent=2)
                dump_pod_logs(pod_id, image)
                return "FAIL", (
                    f"container restarted during the {config.DWELL_SEC}s dwell "
                    "(PID 1 start time changed)"
                )
            return None
        if attempt < attempts:
            log(
                f"ssh re-probe failed ({err}), attempt {attempt}/{attempts}, "
                f"retrying in {config.DWELL_PROBE_SLEEP}s",
                indent=2,
            )
            time.sleep(config.DWELL_PROBE_SLEEP)
    log(
        f"ssh probe failed after dwell ({err}, {attempts} attempt(s)) -- "
        "container crashed -- FAIL",
        indent=2,
    )
    dump_pod_logs(pod_id, image)
    return "FAIL", (
        "container crashed after initial boot "
        f"({config.DWELL_SEC}s dwell re-probe failed: {err})"
    )


def _run_post_dwell_steps(
    pod_id: str, image: str, group: str, log_tail: int = 0,
) -> Optional[_Outcome]:
    """Re-probe ComfyUI and scan logs after the dwell window."""
    if config.DWELL_SEC <= 0:
        return None
    if (
        config.GROUP_TEST_COMFYUI.get(group, False)
        or config.GROUP_TEST_COMFYUI_FUNCTIONAL.get(group, False)
    ):
        log("re-probing ComfyUI after dwell...", indent=2)
        ok, detail = probe_comfyui_alive(pod_id)
        if not ok:
            log(
                f"ComfyUI re-probe FAILED after dwell ({detail})",
                indent=2,
            )
            dump_pod_logs(pod_id, image)
            return "FAIL", (
                f"ComfyUI stopped answering during the {config.DWELL_SEC}s "
                f"dwell (post-dwell probe: {detail})"
            )
        log(f"ComfyUI re-probe passed ({detail})", indent=2)
    if config.GROUP_TEST_VLLM.get(group, False):
        log("re-probing vLLM after dwell...", indent=2)
        ok, detail = probe_vllm_alive(pod_id)
        if not ok:
            log(f"vLLM re-probe FAILED after dwell ({detail})", indent=2)
            dump_pod_logs(pod_id, image)
            return "FAIL", (
                f"vLLM stopped serving or opened up during the "
                f"{config.DWELL_SEC}s dwell ({detail})"
            )
        log(f"vLLM re-probe passed ({detail})", indent=2)
    log("re-scanning container logs after dwell...", indent=2)
    return _run_log_scan_step(pod_id, image, tail=log_tail)


def test_pair(
    image: str, instance: str, group: str, cuda_pin: str = "",
    cloud: str = "",
) -> _Outcome:
    """Returns (status, detail). Statuses:
        'PASS'         — image booted, CUDA check OK, survived dwell
        'FAIL'         — pod was created and the CONTAINER itself proved
                         broken (crashed, CUDA failed, terminal state).
                         Moving to another GPU won't help, the image is bad.
                         `detail` describes which check failed.
        'CREATE_FAIL'  — pod-create returned a non-capacity, non-transient
                         error (bad image tag, registry auth, malformed
                         request, etc.). Like FAIL — another GPU won't fix
                         it. Distinct so the summary doesn't mis-attribute
                         the failure to the container. `detail` is the raw
                         orchestrator error.
        'UNAVAILABLE'  — Runpod has no capacity for this instance — try next
        'STUCK'        — pod was created but Runpod never assigned an SSH
                         endpoint within CREATE_TIMEOUT. Almost always a bad
                         host in the scheduler pool, not an image bug — caller
                         should try a different instance type.
        'BUDGET'       — SPEND_CAP_USD has no room for this pod, so none was
                         created; or the pod outlived its spend hold and was
                         deleted mid-check. Says nothing about the image.

    `group` is the manifest section name (e.g. 'pytorch', 'base_gpu') and
    is used to select the appropriate GPU/CUDA functional check."""
    # Clear first so a label from a previous instance can't leak into an
    # attempt that never reaches the probe (UNAVAILABLE, STUCK).
    _set_host_cuda("")
    is_cpu, gpu_id = _log_attempt_header(image, instance, group, cuda_pin, cloud)

    # CPU pods aren't priced from the GPU catalog and no sweep uses them.
    token, why = (0, "") if is_cpu else spend.reserve(instance, cloud)
    if token is None:
        log(f"not creating a pod: {why}", indent=2)
        return "BUDGET", why
    started = time.monotonic()

    pod_id, early, early_detail = _create_pod_with_retries(
        image, instance, gpu_id, is_cpu, group, cuda_pin, cloud,
    )
    if early:
        spend.release(token)
        return early, early_detail
    # _create_pod_with_retries' contract: when `early` is empty, pod_id is
    # guaranteed non-None. Assert so the type checker can narrow.
    assert pod_id is not None

    register_pod(pod_id)
    log(
        f"pod {pod_id} created, waiting for RUNNING "
        f"(timeout {config.CREATE_TIMEOUT}s)",
        indent=2,
    )
    _attempt.steps = []

    # Under a spend cap the hold is the pod's budget, so the pod lives no
    # longer than it: a slow pull or a hung check would otherwise bill past
    # what the cap approved. The checks it cut short say nothing about the
    # image, so that cell is reported untested (BUDGET), not FAIL.
    expired = threading.Event()
    deleted_at: list[float] = []
    watchdog: Optional[threading.Timer] = None
    if token:
        def _expire() -> None:
            expired.set()
            log(
                f"pod {pod_id} reached its {config.SPEND_RESERVE_MINUTES:g}-minute "
                "spend hold — deleting it",
                indent=2,
            )
            cleanup_pod(pod_id)
            deleted_at.append(time.monotonic())

        remaining = config.SPEND_RESERVE_MINUTES * 60 - (time.monotonic() - started)
        watchdog = threading.Timer(max(0.0, remaining), _expire)
        watchdog.daemon = True
        watchdog.start()

    outcome: _Outcome = ("FAIL", "")
    try:
        outcome = _check_pod(pod_id, image, group, instance)
    except Exception:
        if not expired.is_set():
            raise
    finally:
        if watchdog is not None:
            watchdog.cancel()
        # Always clean up this specific pod, even on exception. An expired
        # hold's timer thread has already deleted it.
        if not expired.is_set():
            cleanup_pod(pod_id)
        # Billing stopped when the timer's delete returned, not when the
        # interrupted check gave up afterwards.
        ended = deleted_at[0] if deleted_at else time.monotonic()
        spend.settle(token, ended - started)
        with _POD_RUNS_LOCK:
            POD_RUNS[(image, group)] = {
                "instance": instance,
                "pod_id": pod_id,
                "host_cuda": _host_cuda_now(),
                "steps": list(getattr(_attempt, "steps", None) or []),
            }
        _attempt.steps = None
    if expired.is_set() and outcome[0] != "PASS":
        return "BUDGET", (
            f"spend cap: the pod outlived its {config.SPEND_RESERVE_MINUTES:g}-minute "
            "spend hold and was deleted before its checks finished"
        )
    return outcome



def _check_pod(
    pod_id: str, image: str, group: str, instance: str = "",
) -> _Outcome:
    """Wait for the pod and run every check in order. The caller owns the
    pod's deletion and its spend."""
    state, wait_detail, endpoint = wait_for_running(pod_id)
    if state != "RUNNING":
        _record_step("SSH ready", ("FAIL", ""))
        return _classify_non_running(state, wait_detail, pod_id, image)
    _record_step("SSH ready", None)

    log(f"smoke check passed: {wait_detail}", indent=2)
    st = pod_state(pod_id)
    # Every later check reuses the endpoint that answered readiness,
    # carried by value. Re-reading ssh.direct would throw away a working
    # proxy connection, and addressing a proxy by (host, port) alone
    # would collide with every other pod on ssh.runpod.io.
    assert endpoint is not None

    # pod_state already carries cudaVersion, so the common path costs no
    # extra request. It is nullable until the scheduler has assigned a
    # machine, hence the retrying fallback.
    host_cuda = st.get("cuda_version") or fetch_pod_cuda_version(pod_id)
    if host_cuda:
        _set_host_cuda(host_cuda)
        log(f"host CUDA: {host_cuda}", indent=2)

    # Sequence the checks. Each returns None on pass/skip, or a FAIL
    # outcome to surface to the caller. Kept as straight-line code
    # (no fancy abstraction) so the failure points stay easy to read
    # in stack traces / logs.
    torch_packages = config.GROUP_TEST_TORCH_PACKAGES.get(group, False)
    if cuda_check_command(image, torch_packages):
        label = (
            "CUDA / torch + torchvision/audio/codec" if torch_packages
            else "CUDA / torch"
        )
    else:
        label = ""
    outcome = _run_cuda_step(endpoint, image, group, pod_id, instance)
    if label:
        _record_step(label, outcome)
    if outcome is not None:
        return outcome
    outcome = _run_hygiene_steps(endpoint, pod_id, image, group)
    if outcome is not None:
        return outcome
    outcome = _run_jupyter_steps(endpoint, pod_id, image, group)
    if config.GROUP_TEST_JUPYTER.get(group, False):
        _record_step("Jupyter via proxy", outcome)
    if outcome is not None:
        return outcome
    outcome = _run_port_steps(endpoint, pod_id, image, group)
    if config.GROUP_TEST_PORTS.get(group):
        _record_step("test ports", outcome)
    if outcome is not None:
        return outcome
    outcome = _run_comfyui_steps(endpoint, pod_id, image, group)
    if config.GROUP_TEST_COMFYUI.get(group, False):
        _record_step("ComfyUI", outcome)
    if outcome is not None:
        return outcome
    outcome = _run_vllm_steps(pod_id, image, group)
    if config.GROUP_TEST_VLLM.get(group, False):
        _record_step("vLLM", outcome)
    if outcome is not None:
        return outcome
    # The Manager step runs before this and logs a pip resolve plus a reboot,
    # so the boot markers need a wider window to still be in the backfill.
    log_tail = (
        config.LOG_API_TAIL_VERBOSE
        if config.GROUP_TEST_COMFYUI_MANAGER.get(group, False)
        else 0
    )
    outcome = _run_log_scan_step(pod_id, image, tail=log_tail)
    if config.LOG_ERROR_SCAN:
        _record_step("log scan", outcome)
    if outcome is not None:
        return outcome
    outcome = _run_dwell_step(endpoint, pod_id, image)
    if outcome is None:
        outcome = _run_post_dwell_steps(pod_id, image, group, log_tail=log_tail)
    if config.DWELL_SEC > 0:
        _record_step(f"alive after {config.DWELL_SEC}s", outcome)
    if outcome is not None:
        return outcome

    dump_pod_logs(pod_id, image)
    return "PASS", ""


def test_image(
    image: str, instances: list[str], group: str, cuda_pin: str = "",
    cloud: str = "",
) -> tuple[str, str, str, str]:
    """Returns (status, note, instance_used, host_cuda).

    `instance_used` is the GPU display name that produced the terminal
    status. For PASS / FAIL it's the actual instance the test landed on.
    For SKIP (no capacity / all stuck), it's an empty string — the test
    never settled on any one instance.

    `host_cuda` is the CUDA version the pod actually landed on, or '' when no
    pod ever booted (SKIP) or the host isn't NVIDIA.

    Iterates instance types until one PASSes. Stops early on FAIL (real
    image bug — no point trying another GPU). UNAVAILABLE (capacity),
    STUCK (Runpod gave us a dead host) and UNVERIFIED (an endpoint that
    never answered) all just move on to the next instance.
    CREATE_FAIL also short-circuits: a non-capacity orchestrator error
    (e.g. bad image tag, registry auth) won't be fixed by another GPU.

    When nothing passed, the final status is the strongest thing we can
    honestly say: UNVERIFIED outranks SKIP, because "we could not tell
    whether this image works" must not be filed under "no capacity".
    """
    log(f"image: {image}")
    attempt = test_pair
    if config.GROUP_CLUSTER.get(group, False):
        # Imported here: cluster_runner reuses this module's step helpers.
        from .cluster_runner import test_cluster_pair
        attempt = test_cluster_pair
    stuck_instances: list[str] = []
    unavailable_instances: list[str] = []
    quota_hit = False
    unverified: list[tuple[str, str]] = []
    last_create_error = ""
    last_create_inst = ""
    budget_detail = ""
    budget_inst = ""
    for inst in instances:
        set_worker_context(inst)
        try:
            result, detail = attempt(image, inst, group, cuda_pin, cloud)
        finally:
            set_worker_context(None)
        host_cuda = _take_host_cuda()
        if result == "PASS":
            return "PASS", "", inst, host_cuda
        if result == "FAIL":
            return (
                "FAIL",
                detail or "container did not stay healthy",
                inst,
                host_cuda,
            )
        if result == "CREATE_FAIL":
            # Last create error is most informative — capacity-shortage 5xx
            # would have been UNAVAILABLE, so this is a genuine orchestrator
            # rejection. Try one more instance in case it's instance-specific,
            # but remember the error in case all fail.
            last_create_error = detail
            last_create_inst = inst
            continue
        if result == "BUDGET":
            # Holds only grow until pods finish, and candidates are tried in
            # order, so the rest of the list wouldn't fit either.
            budget_detail, budget_inst = detail, inst
            break
        if result == "STUCK":
            stuck_instances.append(inst)
        if result == "UNVERIFIED":
            unverified.append((inst, detail))
        if result == "UNAVAILABLE":
            unavailable_instances.append(inst)
            quota_hit = quota_hit or detail == ACCOUNT_GPU_QUOTA_NOTE
    if last_create_error:
        # We never got past pod-create on any instance and the errors
        # weren't capacity-shortages. Surface the last orchestrator error
        # — this is usually an image / auth / registry problem.
        return "FAIL", last_create_error, last_create_inst, ""
    if unverified:
        insts = [inst for inst, _d in unverified]
        # An unresponsive SSH endpoint is only one of the ways a check can
        # come back unverified, so the reason has to come from the attempt.
        reason = unverified[0][1] or "no reason recorded"
        log(
            f"{len(unverified)} instance(s) left the image unverified "
            f"({insts}) — {reason}",
            indent=1,
        )
        return (
            "UNVERIFIED",
            (
                "could not determine whether the image works"
                + _over_candidates(len(unverified))
                + f" — {reason}"
            ),
            ", ".join(insts),
            "",
        )
    if budget_detail:
        log(f"not tested: {budget_detail}", indent=1)
        return "SKIP", budget_detail, budget_inst, ""
    if stuck_instances:
        # We tried every instance and Runpod never gave us a working host
        # on any of them — surface that distinctly from "no capacity at
        # all".
        log(
            f"all {len(instances)} instances either unavailable or stuck "
            f"(stuck: {stuck_instances})",
            indent=1,
        )
        return (
            "SKIP",
            (
                "Runpod never assigned an SSH endpoint"
                + _over_candidates(len(stuck_instances))
                + " — likely a scheduler issue, try again later"
            ),
            ", ".join(stuck_instances),
            "",
        )
    reason = ACCOUNT_GPU_QUOTA_NOTE if quota_hit else "no capacity"
    log(f"all {len(instances)} instances unavailable ({reason})", indent=1)
    return (
        "SKIP",
        reason + _over_candidates(len(instances)),
        ", ".join(unavailable_instances),
        "",
    )
