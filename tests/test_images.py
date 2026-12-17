#!/usr/bin/env python3
"""Smoke-test Runpod container images.

Entry point. See ./README.md for the manifest schema, env vars, and how
the CUDA / Jupyter checks work. All implementation lives in the
runpod_smoke/ package next to this file.

Usage:
    ./test_images.py [path/to/images.yaml] [group_filter]

Requirements: a Runpod API key (RUNPOD_API_KEY or ~/.runpod/config.toml),
python3 >= 3.9
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# When invoked via a symlink (we keep one at /tmp/runpod-scripts/testing/),
# Python puts the symlink's directory on sys.path, NOT the directory that
# actually contains the `runpod_smoke/` package. Resolve the real path so
# our package imports work regardless of how the script was launched.
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

from runpod_smoke import api, cluster_report, config, spend
from runpod_smoke.cluster import (
    cluster_catalog, cluster_types_for, parse_cluster_types,
)
from runpod_smoke.instances import (
    _apply_exclude_filter,
    below_floor_reason,
    cuda_axis_for,
    cuda_versions_offered,
    discover_gpu_catalog,
    discover_gpu_id_map,
    is_known_gpu,
    resolve_instances,
    uncovered_reason,
)
from runpod_smoke.log import ensure_worker_tag, log
from runpod_smoke.manifest import (
    _normalize_bool,
    _normalize_cuda_version,
    parse_manifest,
)
from runpod_smoke.pod import list_registries
from runpod_smoke.runner import (
    ACCOUNT_GPU_QUOTA_NOTE, HOST_START_FAILURE_NOTE, pod_run, test_image,
)


# Each entry: (image, group, instances-to-try, cuda_pin, cloud). One pod is
# created per entry; the runner iterates instances internally until something
# settles. `cuda_pin` is "" unless the group has a CUDA axis. `cloud` is the
# tier the job was planned against — it must travel with the job, since the
# catalog is re-fetched per tier and jobs from both run in one pool.
Job = tuple[str, str, list[str], str, str]

# Per-attempt outcome:
#   (image, status, note, instance_used, host_cuda, requested_cuda, cloud)
# `requested_cuda` is the pinned version, kept separately so a SKIPped
# attempt still says WHICH cell of the matrix it belongs to. A list avoids
# overwriting rows when one GPU produces several jobs.
Result = tuple[str, str, str, str, str, str, str]


# ---------------------------------------------------------------------------
# CLI / preflight
# ---------------------------------------------------------------------------


def _parse_args() -> tuple[Path, Optional[str]]:
    """argv → (manifest_path, optional group filter). No validation here
    — that's `_check_prereqs`'s job."""
    images_path = Path(sys.argv[1] if len(sys.argv) > 1 else "images")
    group_filter = sys.argv[2] if len(sys.argv) > 2 else None
    return images_path, group_filter


def _check_prereqs(manifest_path: Path) -> Optional[int]:
    """Return None on success, or an exit-code int on failure. Verifies:
      1. the manifest file actually exists
      2. the REST API v2 accepts our key
    The GPU catalog is best-effort — the script degrades gracefully
    without it. Registry auth is checked separately, in main()."""
    if not manifest_path.is_file():
        log(f"Images manifest not found: {manifest_path}")
        return 1
    if config.RUNPOD_ENV not in config.VALID_ENVS:
        log(
            f"RUNPOD_ENV={config.RUNPOD_ENV!r} is not one of "
            f"{', '.join(config.VALID_ENVS)}"
        )
        return 1
    log(
        f"target: RUNPOD_ENV={config.RUNPOD_ENV} (API {config.API_ORIGIN}, "
        f"proxy *.{config.PROXY_DOMAIN})"
    )
    ok, detail = api.api_available()
    if not ok:
        log(detail)
        return 1
    return None


# ---------------------------------------------------------------------------
# Runtime-state initialization (GPU map + catalog + registry auth)
# ---------------------------------------------------------------------------


def _init_gpu_catalog() -> None:
    # One request now serves both the id map and the price/vRAM filters.
    # Availability and CUDA versions are scoped to config.CLOUD_TYPE, so this
    # is re-run per tier; GPU ids are tier-independent and just get refreshed.
    config.GPU_CATALOG[:] = discover_gpu_catalog()
    config.GPU_ID_MAP.update(discover_gpu_id_map())
    if config.GPU_CATALOG:
        with_cuda = sum(1 for g in config.GPU_CATALOG if g.get("cudaVersions"))
        log(
            f"loaded {len(config.GPU_CATALOG)} GPU types from "
            f"GET /v2/catalog/gpus for cloud={config.CLOUD_TYPE} "
            f"({with_cuda} reporting CUDA availability)"
        )
    else:
        log(
            "warn: no GPU catalog — budget-based instance selection "
            "(max_price_per_hour) will be disabled. Set RUNPOD_API_KEY or "
            "ensure ~/.runpod/config.toml has 'apikey'."
        )


def _init_registry_auth() -> Optional[int]:
    """Resolve the credential to attach to every pod. Exit code on failure.

    Asking for a credential that the account doesn't have is fatal: we
    would otherwise fall back to a pull the caller didn't ask for and
    only find out from a rate-limit or auth error inside the pod.
    """
    if config.REGISTRY_AUTH_ID:
        log(f"using registry auth: {config.REGISTRY_AUTH_ID} (REGISTRY_AUTH_ID)")
        return None
    if not config.REGISTRY_AUTH_NAME:
        log(
            "no registry auth requested — pulls will be anonymous, which "
            "works for public images but shares Docker Hub's rate limit"
        )
        return None

    registries = list_registries()
    if registries is None:
        print("::error::GET /v2/registries failed — cannot resolve "
              f"registry auth '{config.REGISTRY_AUTH_NAME}'")
        return 1
    for item in registries:
        if (item.get("name") or "").lower() == config.REGISTRY_AUTH_NAME.lower():
            config.REGISTRY_AUTH_ID = item.get("id") or ""
            break
    if not config.REGISTRY_AUTH_ID:
        have = ", ".join(sorted(r.get("name") or "?" for r in registries))
        print(f"::error::registry auth '{config.REGISTRY_AUTH_NAME}' not found "
              f"in this Runpod account (has: {have or 'none'})")
        return 1
    log(
        f"using registry auth: {config.REGISTRY_AUTH_ID} "
        f"('{config.REGISTRY_AUTH_NAME}')"
    )
    return None


# ---------------------------------------------------------------------------
# Manifest derivatives (per-group lookup dicts) + instance resolution
# ---------------------------------------------------------------------------


def _coerce_ports(raw_ports: object, group: str) -> list[tuple[int, str]]:
    """Coerce optional `test_ports` entries to (port, path) pairs.

    An entry is `<port>` (probe `/`) or `<port>/<path>` (probe that path,
    e.g. `80/health`). The path is everything from the first `/`.
    """
    if not isinstance(raw_ports, list):
        return []
    ports: list[tuple[int, str]] = []
    for entry in raw_ports:
        text = str(entry).strip()
        port_text, sep, path = text.partition("/")
        try:
            port = int(port_text.strip())
        except (TypeError, ValueError):
            log(
                f"warn: group '{group}': test_ports entry {entry!r} "
                "is not a valid TCP port — skipping"
            )
            continue
        if not 1 <= port <= 65535:
            log(
                f"warn: group '{group}': test_ports entry {entry!r} "
                "is outside 1–65535 — skipping"
            )
            continue
        ports.append((port, f"/{path}" if sep else "/"))
    return ports


def _coerce_str_list(raw: object) -> list[str]:
    """Coerce an optional manifest list to stripped, non-empty strings."""
    if not isinstance(raw, list):
        return []
    return [s for s in (str(entry).strip() for entry in raw) if s]


def _apply_hygiene_flags(grp: str, contents: dict) -> None:
    """Populate the opt-in image hygiene flags for one manifest group.

    Kept separate from the other overrides because these five travel
    together: they are the checks that look at how the image is assembled
    rather than at whether it boots."""
    if _normalize_bool(contents.get("test_pip_check")):
        config.GROUP_TEST_PIP_CHECK[grp] = True
        allowed = _coerce_str_list(contents.get("pip_check_allow"))
        if allowed:
            config.GROUP_PIP_CHECK_ALLOW[grp] = allowed
        log(
            f"group '{grp}': test_pip_check=true "
            f"({len(allowed)} known conflict(s) allowed)"
        )

    revoked = _coerce_str_list(contents.get("revoked_ca_names"))
    if revoked:
        config.GROUP_REVOKED_CA_NAMES[grp] = revoked

    if _normalize_bool(contents.get("test_ca_certs")):
        config.GROUP_TEST_CA_CERTS[grp] = True
        floor = str(contents.get("min_ca_certs_version") or "").strip()
        if floor:
            config.GROUP_MIN_CA_CERTS_VER[grp] = floor
        log(
            f"group '{grp}': test_ca_certs=true "
            f"(revoked={revoked or 'default'}, "
            f"min version={floor or 'not enforced'})"
        )

    if _normalize_bool(contents.get("test_python_tls")):
        config.GROUP_TEST_PYTHON_TLS[grp] = True
        venv = str(contents.get("python_tls_venv") or "").strip()
        if venv:
            config.GROUP_PYTHON_TLS_VENV[grp] = venv
        log(
            f"group '{grp}': test_python_tls=true "
            f"(certifi bundle{f', venv {venv}' if venv else ''})"
        )

    if _normalize_bool(contents.get("test_uv")):
        config.GROUP_TEST_UV[grp] = True
        log(f"group '{grp}': test_uv=true (single uv on PATH, resolve works)")

    if _normalize_bool(contents.get("test_virtualenv")):
        config.GROUP_TEST_VIRTUALENV[grp] = True
        log(
            f"group '{grp}': test_virtualenv=true "
            "(every shipped python3.X interpreter)"
        )

    if _normalize_bool(contents.get("test_python_path")):
        config.GROUP_TEST_PYTHON_PATH[grp] = True
        log(
            f"group '{grp}': test_python_path=true "
            "(apt's dist-packages only on the system python3)"
        )

    if _normalize_bool(contents.get("test_autoresearch")):
        config.GROUP_TEST_AUTORESEARCH[grp] = True
        log(f"group '{grp}': test_autoresearch=true (train.py runs end to end)")

    if _normalize_bool(contents.get("test_burn")):
        config.GROUP_TEST_BURN[grp] = True
        log(f"group '{grp}': test_burn=true (starter runs on CUDA and Vulkan)")

    if _normalize_bool(contents.get("test_blender")):
        config.GROUP_TEST_BLENDER[grp] = True
        log(f"group '{grp}': test_blender=true (GPU renders, MCP endpoint, handler)")

    if _normalize_bool(contents.get("test_dcgm_exporter")):
        config.GROUP_TEST_DCGM_EXPORTER[grp] = True
        log(
            f"group '{grp}': test_dcgm_exporter=true "
            "(:9400 serves the dashboard series with a hostname label)"
        )
    if _normalize_bool(contents.get("test_ray")):
        config.GROUP_TEST_RAY[grp] = True
        log(f"group '{grp}': test_ray=true (one-node Ray head, GPU task, metrics)")


def _apply_cuda_axis(group: str, raw: object) -> None:
    """Read the `cuda_versions:` manifest field for one group.

    Accepts the literal `all` (every version the GPU reports capacity for),
    `allowed` (the same, minus versions below the image's own CUDA floor),
    or a list of exact X.Y versions. Enabling it turns each candidate GPU
    into one job per version and pins the host with
    `gpu.allowedCudaVersions`, which the API matches exactly — so a
    `min_cuda_version` floor on the same group would be both redundant and
    rejected, and is dropped here.
    """
    if raw is None or raw == "":
        return
    entries = raw if isinstance(raw, list) else [raw]
    keywords = {str(e).strip().strip('"\'').lower() for e in entries}
    wants_allowed = "allowed" in keywords
    wants_all = wants_allowed or "all" in keywords
    versions: list[str] = []
    if not wants_all:
        for entry in entries:
            normalized = _normalize_cuda_version(entry)
            if normalized:
                versions.append(normalized)
            else:
                log(
                    f"warn: group '{group}': cuda_versions entry {entry!r} "
                    "is not an X.Y version — skipping"
                )
    if not (wants_all or versions):
        return
    if wants_allowed:
        config.GROUP_CUDA_ALL[group] = True
        config.GROUP_CUDA_ALLOWED[group] = True
        # The axis drops min_cuda_version below; keep it as the floor for
        # images whose tag carries none.
        floor = config.GROUP_MIN_CUDA.get(group)
        if floor:
            config.GROUP_CUDA_FLOOR[group] = floor
        log(
            f"group '{group}': cuda_versions=allowed (one job per GPU x every "
            "CUDA version with capacity at or above the image's floor"
            + (f"; group floor {floor}" if floor else "")
            + ")"
        )
    elif wants_all:
        config.GROUP_CUDA_ALL[group] = True
        log(
            f"group '{group}': cuda_versions=all (one job per GPU x every "
            "CUDA version that GPU reports capacity for)"
        )
    else:
        config.GROUP_CUDA_VERSIONS[group] = versions
        log(
            f"group '{group}': cuda_versions={versions} "
            "(pinned via gpu.allowedCudaVersions, exact match)"
        )
    if config.GROUP_MIN_CUDA.pop(group, None):
        log(
            f"group '{group}': dropped min_cuda_version — a CUDA axis pins "
            "exact versions and the API rejects both fields together",
            indent=1,
        )


def _positive_int(raw: object, field: str, group: str, default: int) -> int:
    if raw is None or raw == "":
        return default
    try:
        value = int(str(raw).strip())
    except ValueError:
        value = 0
    if value < 1:
        raise ValueError(
            f"group '{group}': {field} must be a positive integer, got {raw!r}"
        )
    return value


def _apply_cluster_flags(grp: str, contents: dict) -> None:
    """`cluster: true` runs the group as an Instant Cluster (cluster_runner).

    Jupyter is part of the cluster contract, so it is switched on rather
    than left to `test_jupyter`. Refuses to run outside dev unless
    ALLOW_PROD_CLUSTERS=1 — see config.ALLOW_PROD_CLUSTERS."""
    if not _normalize_bool(contents.get("cluster")):
        return
    if config.RUNPOD_ENV != "dev" and not config.ALLOW_PROD_CLUSTERS:
        raise ValueError(
            f"group '{grp}' is a cluster group but RUNPOD_ENV={config.RUNPOD_ENV}; "
            "prod clusters are billed per node, so set ALLOW_PROD_CLUSTERS=1 to "
            "confirm, or use RUNPOD_ENV=dev with a dev API key."
        )
    config.GROUP_CLUSTER[grp] = True
    config.GROUP_TEST_JUPYTER[grp] = True
    nodes = _positive_int(
        contents.get("cluster_nodes"), "cluster_nodes", grp,
        config.DEFAULT_CLUSTER_NODES,
    )
    config.GROUP_CLUSTER_NODES[grp] = nodes
    gpus = _positive_int(
        contents.get("cluster_gpus_per_node"), "cluster_gpus_per_node", grp, 0,
    )
    if gpus:
        config.GROUP_CLUSTER_GPUS_PER_NODE[grp] = gpus
    if contents.get("cluster_types") is not None:
        config.GROUP_CLUSTER_TYPES[grp] = parse_cluster_types(
            contents["cluster_types"], f"group '{grp}' cluster_types",
        )
    types = cluster_types_for(grp)
    ignored = [k for k in ("check_all_gpu", "cuda_versions") if contents.get(k)]
    log(
        f"group '{grp}': cluster=true ({nodes} nodes x "
        f"{gpus or 'smallest offered'} GPU(s); SSH + Jupyter on every node, "
        f"Grafana on node-0 :{config.GRAFANA_PORT}; types {' -> '.join(types)})"
        + (f" — ignoring {', '.join(ignored)}" if ignored else "")
    )


def _apply_manifest_overrides(manifest: dict[str, dict]) -> None:
    """Populate the per-group dicts on `config` that `pod.create_pod` and
    `runner.test_pair` consult at run-time: `GROUP_MIN_CUDA` (fallback
    CUDA version for images with an opaque tag like `25.11`)
    `GROUP_TEST_JUPYTER` (opt-in for the Jupyter probes),
    `GROUP_TEST_TORCH_PACKAGES` (opt-in for the torchvision/torchaudio part
    of the CUDA check), and
    `GROUP_TEST_PORTS` (generic public HTTP service probes),
    `GROUP_CHECK_ALL_GPU` (one independent job per matching GPU), the
    ComfyUI reachability / functional-generation opt-ins, and the image
    hygiene opt-ins (`_apply_hygiene_flags`)."""
    for grp, contents in manifest.items():
        normalized = _normalize_cuda_version(contents.get("min_cuda_version"))
        if normalized:
            config.GROUP_MIN_CUDA[grp] = normalized
            log(
                f"group '{grp}': min_cuda_version={normalized} "
                "(applied when image tag has no embedded CUDA)"
            )
    for grp, contents in manifest.items():
        patterns = [str(p) for p in contents.get("exclude_instances") or []]
        if patterns:
            config.GROUP_EXCLUDE_INSTANCES[grp] = patterns
    for grp, contents in manifest.items():
        if _normalize_bool(contents.get("test_jupyter")):
            config.GROUP_TEST_JUPYTER[grp] = True
            # JUPYTER_TEST_PASSWORD is a hard-coded throw-away token for
            # short-lived test pods (see config.py), but we still redact
            # it in logs so the pattern stays clean for CodeQL and any
            # future operator who copy-pastes the log into a ticket.
            log(
                f"group '{grp}': test_jupyter=true "
                "(JUPYTER_PASSWORD=<redacted>, expose 8888/http)"
            )
    for grp, contents in manifest.items():
        if _normalize_bool(contents.get("test_torch_packages")):
            config.GROUP_TEST_TORCH_PACKAGES[grp] = True
            log(
                f"group '{grp}': test_torch_packages=true "
                "(torchvision, torchaudio and torchcodec ops required)"
            )
    for grp, contents in manifest.items():
        ports = _coerce_ports(contents.get("test_ports"), grp)
        if ports:
            config.GROUP_TEST_PORTS[grp] = ports
            log(
                f"group '{grp}': test_ports={ports} "
                "(expose as <port>/http, probe public proxy first)"
            )
    for grp, contents in manifest.items():
        _apply_cluster_flags(grp, contents)
    for grp, contents in manifest.items():
        _apply_hygiene_flags(grp, contents)
    for grp, contents in manifest.items():
        _apply_cuda_axis(grp, contents.get("cuda_versions"))
    for grp, contents in manifest.items():
        if _normalize_bool(contents.get("check_all_gpu")):
            config.GROUP_CHECK_ALL_GPU[grp] = True
            log(
                f"group '{grp}': check_all_gpu=true "
                "(one independent smoke job per resolved GPU)"
            )
        reach = _normalize_bool(contents.get("test_comfyui"))
        functional = _normalize_bool(contents.get("test_comfyui_functional"))
        manager = _normalize_bool(contents.get("test_comfyui_manager"))
        if functional:
            config.GROUP_TEST_COMFYUI_FUNCTIONAL[grp] = True
            log(
                f"group '{grp}': test_comfyui_functional=true "
                "(provision model, run workflow, validate PNG)"
            )
        if manager:
            config.GROUP_TEST_COMFYUI_MANAGER[grp] = True
            log(
                f"group '{grp}': test_comfyui_manager=true "
                "(install a node via ComfyUI-Manager, reboot, verify it imports)"
            )
        if reach or functional or manager:
            config.GROUP_TEST_COMFYUI[grp] = True
            log(
                f"group '{grp}': test_comfyui=true "
                f"(proxy-first reachability on :{config.COMFYUI_PORT})"
            )
        if _normalize_bool(contents.get("test_vllm")):
            config.GROUP_TEST_VLLM[grp] = True
            log(
                f"group '{grp}': test_vllm=true (auth gate and one "
                f"completion on :{config.VLLM_PORT}, model "
                f"{config.VLLM_TEST_MODEL})"
            )


def _resolve_all_instances(manifest: dict[str, dict]) -> dict[str, list[str]]:
    """Per-group instance lookup — done up-front so we can warn about
    typos / empty lists once, instead of per-job."""
    return {
        grp: (
            _resolve_cluster_instances(grp, contents)
            if config.GROUP_CLUSTER.get(grp)
            else resolve_instances(grp, contents)
        )
        for grp, contents in manifest.items()
    }


def _resolve_cluster_instances(group: str, contents: dict) -> list[str]:
    """Cluster groups take their explicit `instances:` as given; without
    them, every GPU type Instant Clusters offer, cheapest node first. The
    per-pod budget/vRAM filters don't apply — cluster pricing differs."""
    if contents.get("instances"):
        return resolve_instances(group, contents)
    catalog = cluster_catalog() or []
    names = [gpu.gpu_id for gpu in catalog]
    names = _apply_exclude_filter(
        names, list(contents.get("exclude_instances") or []), group_name=group,
    )
    log(
        f"group '{group}': cluster GPU candidates: {', '.join(names) or '(none)'}"
    )
    return names


def _warn_unknown_instances(resolved: dict[str, list[str]]) -> None:
    """Surface manifest entries that don't map to any Runpod display name
    (typos / casing) so the user sees them once at startup instead of
    inside the per-job logs."""
    unmapped = sorted({
        inst
        for instances in resolved.values()
        for inst in instances
        if not config.is_cpu_instance(inst) and not is_known_gpu(inst)
        # Cluster candidates from the cluster catalog are gpu ids.
        and inst not in config.GPU_ID_MAP.values()
    })
    if not unmapped:
        return
    log(
        f"warn: {len(unmapped)} instance(s) don't match any Runpod "
        "displayName — check spelling/casing:"
    )
    for inst in unmapped:
        log(f"  - {inst!r}", indent=1)


def _log_budget_picks(
    manifest: dict[str, dict],
    resolved: dict[str, list[str]],
) -> None:
    """For each budget-mode group, log what the catalog filter picked.
    Particularly useful when the user wrote `max_price_per_hour: X` and
    wants to see which GPUs cleared the threshold."""
    for grp, instances in resolved.items():
        contents = manifest[grp]
        if "max_price_per_hour" not in contents or contents.get("instances"):
            continue
        budget = contents["max_price_per_hour"]
        preview = ", ".join(instances[:8]) + (
            f", ... (+{len(instances) - 8} more)" if len(instances) > 8 else ""
        )
        log(
            f"group '{grp}': budget ≤ ${budget}/hr → {len(instances)} "
            f"candidate(s): {preview or '(none — no GPU fits)'}"
        )


# ---------------------------------------------------------------------------
# Job fan-out
# ---------------------------------------------------------------------------


def _build_jobs(
    manifest: dict[str, dict],
    resolved: dict[str, list[str]],
    group_filter: Optional[str],
    results: list[Result],
    cloud: str,
) -> list[Job]:
    """Flatten the manifest into a list of `(image, group, instances)`
    jobs that can run independently. Groups with no resolvable instances
    are recorded directly into `results` as SKIPs (caller handles the
    summary print).

    Called once per cloud tier; `cloud` is stamped on every job produced.
    CPU groups are planned only in the first pass — their candidate labels
    already carry a tier each (see `config.CPU_CANDIDATES`)."""
    jobs: list[Job] = []
    first_pass = cloud == config.CLOUD_TYPES[0]
    for group, contents in manifest.items():
        if group_filter and group != group_filter:
            continue
        if group in config.CPU_GROUP_NAMES and not first_pass:
            continue
        # Clusters are one tier with no CUDA axis: plan them once.
        is_cluster = config.GROUP_CLUSTER.get(group, False)
        if is_cluster and not first_pass:
            continue
        instances = resolved.get(group, [])
        if not instances:
            if not first_pass:
                continue
            log(
                f"skipping group '{group}': no instances resolved "
                "(none of 'instances:', 'max_price_per_hour:' or "
                "'check_all_gpu:' produced candidates)"
            )
            for img in contents.get("images", []):
                results.append(
                    (img, "SKIP", "no instances configured", "", "", "", cloud)
                )
            continue
        check_all = config.GROUP_CHECK_ALL_GPU.get(group, False)
        cuda_axis = bool(
            config.GROUP_CUDA_ALL.get(group)
            or config.GROUP_CUDA_VERSIONS.get(group)
        )
        for img in contents.get("images", []):
            if is_cluster:
                jobs.append((img, group, instances, "", cloud))
            elif cuda_axis and check_all:
                jobs.extend(
                    _cuda_matrix_jobs(img, group, instances, results, cloud)
                )
            elif cuda_axis:
                jobs.extend(
                    _cuda_per_version_jobs(img, group, instances, results, cloud)
                )
            elif check_all:
                jobs.extend((img, group, [inst], "", cloud) for inst in instances)
            else:
                jobs.append((img, group, instances, "", cloud))
    return jobs


def _cuda_matrix_jobs(
    image: str, group: str, instances: list[str], results: list[Result],
    cloud: str,
) -> list[Job]:
    """One job per (GPU, CUDA version) — the full matrix, for check_all_gpu.

    Versions with no free capacity are dropped rather than attempted: the
    API matches `allowedCudaVersions` exactly and answers a full pool with a
    capacity error, so trying them would just buy SKIP rows. A GPU that
    reports nothing usable is recorded as a SKIP so it still shows up in the
    matrix instead of vanishing.
    """
    jobs: list[Job] = []
    for inst in instances:
        versions = cuda_axis_for(group, inst, image)
        if not versions:
            # No version reached a pod-create, so requested_cuda stays empty
            # and the pivot shows this GPU as an all-dots row. The note has
            # to carry the scope, since the CUDA column has nothing to show.
            reason = (
                below_floor_reason(group, inst, image) or uncovered_reason(inst)
            )
            results.append((
                image, "SKIP",
                f"GPU not covered: {reason}",
                inst, "", "", cloud,
            ))
            continue
        jobs.extend((image, group, [inst], v, cloud) for v in versions)
    return jobs


def _cuda_per_version_jobs(
    image: str, group: str, instances: list[str], results: list[Result],
    cloud: str,
) -> list[Job]:
    """One job per CUDA version, each keeping the full candidate list.

    Without `check_all_gpu` the contract is "try candidates until one
    passes", and adding a CUDA axis shouldn't silently turn that into a
    full product — that would multiply a budget-filtered pool of ~20 cards
    into ~40 pods. So each version gets one job whose candidates are the
    GPUs that actually offer it, and the runner short-circuits on the first
    PASS exactly as it does without the axis.

    When no candidate offers a usable version there is nothing to create,
    and the missing coverage is recorded as a SKIP. Returning an empty list
    silently would leave the run with no result rows at all, which
    `_print_summary` reads as "nothing failed" and exits 0 — a sweep that
    tested nothing would look identical to one that passed, whatever
    `ON_SKIP` says.
    """
    per_version: dict[str, list[str]] = {}
    for inst in instances:
        for version in cuda_axis_for(group, inst, image):
            per_version.setdefault(version, []).append(inst)
    if not per_version:
        reasons = "; ".join(
            f"{inst} ({uncovered_reason(inst)})" for inst in instances[:4]
        )
        if len(instances) > 4:
            reasons += f"; +{len(instances) - 4} more"
        results.append((
            image, "SKIP",
            f"no testable CUDA version on any of {len(instances)} "
            f"candidate instance type(s): {reasons}",
            instances[0] if len(instances) == 1 else "",
            "", "", cloud,
        ))
        return []
    return [
        (image, group, candidates, version, cloud)
        for version, candidates in sorted(per_version.items(), reverse=True)
    ]


def _warn_unviable_cuda_axis(
    manifest: dict[str, dict], resolved: dict[str, list[str]],
) -> None:
    """Warn when a CUDA axis could never have produced a single job.

    Runs before any pod is created. Without this the run is silent: every
    GPU turns into a SKIP row, `ON_SKIP=pass` keeps the job green, and a
    sweep that tested nothing looks the same as one that passed.

    Only misconfiguration is reported. "Versions exist and match, but none
    has capacity right now" is transient, already visible as per-GPU SKIP
    rows, and would fire on healthy runs — so it stays silent here.
    """
    for group in manifest:
        candidates = resolved.get(group, [])
        if not candidates:
            continue
        all_mode = config.GROUP_CUDA_ALL.get(group, False)
        requested = config.GROUP_CUDA_VERSIONS.get(group) or []
        if not (all_mode or requested):
            continue
        offered: set[str] = set()
        for inst in candidates:
            offered |= set(cuda_versions_offered(inst, only_available=False))
        if not offered:
            log(
                f"::warning::group '{group}': cuda_versions is set but none "
                f"of the {len(candidates)} candidate GPUs reports any CUDA "
                f"version in the {config.CLOUD_TYPE.upper()} cloud, so no "
                "pod can be created. Either the candidates live in the other "
                "cloud tier, or they are AMD — the axis only applies to "
                "NVIDIA, so drop cuda_versions for a ROCm sweep."
            )
        elif requested and not set(requested) & offered:
            log(
                f"::warning::group '{group}': cuda_versions="
                f"{sorted(requested)} but the candidate GPUs only offer "
                f"{sorted(offered)}, so nothing will be tested."
            )


def _cap_jobs(jobs: list[Job]) -> list[Job]:
    """Enforce MAX_CUDA_COMBOS so a stray sweep can't run for a day."""
    if len(jobs) <= config.MAX_CUDA_COMBOS:
        return jobs
    log(
        f"warn: {len(jobs)} jobs exceeds MAX_CUDA_COMBOS="
        f"{config.MAX_CUDA_COMBOS} — dropping the last "
        f"{len(jobs) - config.MAX_CUDA_COMBOS}. Narrow the sweep with "
        "min-vram-gb / exclude-instances, or raise the cap deliberately."
    )
    return jobs[:config.MAX_CUDA_COMBOS]


# ---------------------------------------------------------------------------
# Job execution
# ---------------------------------------------------------------------------


def _run_jobs_serial(jobs: list[Job]) -> list[Result]:
    """Single-threaded run — no worker tags, simpler logs, group-header
    banner each time the group changes."""
    out: list[Result] = []
    current_group: Optional[str] = None
    for img, group, instances, cuda_pin, cloud in jobs:
        if group != current_group:
            print()
            log(f"---------- group: {group} ----------")
            current_group = group
        status, note, instance, host_cuda = test_image(
            img, instances, group, cuda_pin, cloud
        )
        out.append((img, status, note, instance, host_cuda, cuda_pin, cloud))
    return out


def _job_note(cuda_pin: str, cloud: str) -> str:
    """Trailing detail for the start/done lines — only what varies."""
    parts = []
    if cuda_pin:
        parts.append(f"cuda={cuda_pin}")
    if len(config.CLOUD_TYPES) > 1:
        parts.append(f"cloud={cloud}")
    return (" " + " ".join(parts)) if parts else ""


def _run_one_tagged_job(job: Job) -> Result:
    """ThreadPool worker. The W<N> tag is assigned to the THREAD (not the
    job), so e.g. with 5 jobs and 3 workers you still see only W1/W2/W3,
    each handling 1-2 jobs sequentially."""
    img, grp, insts, cuda_pin, cloud = job
    ensure_worker_tag()
    pin_note = _job_note(cuda_pin, cloud)
    log(f"start [group={grp}] image={img}{pin_note}")
    status, note, instance, host_cuda = test_image(
        img, insts, grp, cuda_pin, cloud
    )
    log(f"done  [group={grp}] image={img}{pin_note} -> {status}")
    return img, status, note, instance, host_cuda, cuda_pin, cloud


def _run_jobs_parallel(jobs: list[Job]) -> list[Result]:
    """ThreadPool fan-out capped at MAX_PARALLEL. Each worker holds at
    most one pod at a time. Results come back in job order."""
    with ThreadPoolExecutor(max_workers=config.MAX_PARALLEL) as pool:
        futures = [pool.submit(_run_one_tagged_job, job) for job in jobs]
        return [fut.result() for fut in futures]


def _run_jobs_once(jobs: list[Job], label: str = "running") -> list[Result]:
    """Run every job once; one Result per job, in job order."""
    print()
    log(
        f"==================== {label} {len(jobs)} job(s) "
        f"with MAX_PARALLEL={config.MAX_PARALLEL} ===================="
    )
    if config.MAX_PARALLEL <= 1:
        return _run_jobs_serial(jobs)
    return _run_jobs_parallel(jobs)


# Outcomes that say nothing about the image — Runpod had no capacity, or the
# host never answered — so running the job again later can change them. FAIL
# is a verdict on the image and is never retried.
_RETRYABLE = ("SKIP", "UNVERIFIED")


def _merge_retry(old: Result, new: Result) -> Result:
    """Keep the strongest honest outcome across attempts.

    A retry that lands on no capacity must not downgrade an earlier
    UNVERIFIED to SKIP: under ON_SKIP=warn that would turn "we could not
    tell whether this image works" into a green job."""
    if new[1] == "SKIP" and old[1] == "UNVERIFIED":
        return old
    return new


def _run_jobs(jobs: list[Job], results: list[Result]) -> None:
    """Run all jobs, then re-run the ones that ended SKIP / UNVERIFIED.

    Capacity comes and goes within minutes, so waiting and trying the same
    candidates again usually lands a pod — this is the manual "re-run failed
    jobs" click, done in-process and only for the jobs that need it. Retries
    are off under ON_SKIP=pass: those runs already accept SKIPs, and the
    catalog sweep that uses it would multiply its pod count for nothing.
    """
    if not jobs:
        log("no jobs to run after filtering")
        return
    final = _run_jobs_once(jobs)
    rounds = config.SKIP_RETRIES if config.ON_SKIP != "pass" else 0
    for attempt in range(1, rounds + 1):
        pending = [i for i, r in enumerate(final) if r[1] in _RETRYABLE]
        if not pending:
            break
        delay = config.SKIP_RETRY_DELAY * (
            1 if config.SKIP_RETRY_BACKOFF == "fixed" else attempt
        )
        print()
        log(
            f"::notice::{len(pending)} job(s) ended SKIP/UNVERIFIED (no "
            f"capacity or unresponsive host) — retry {attempt}/{rounds} "
            f"in {delay}s"
        )
        time.sleep(delay)
        retried = _run_jobs_once(
            [jobs[i] for i in pending], label=f"retry {attempt}/{rounds}:"
        )
        for i, new in zip(pending, retried):
            final[i] = _merge_retry(final[i], new)
    results.extend(final)


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------


def _format_result_line(want: str, img: str, status: str, note: str,
                        instance: str, host_cuda: str = "",
                        cloud: str = "") -> Optional[str]:
    """Format one row of the summary, or None when this result doesn't
    belong in the `want` bucket. CPU labels ('cpu-secure', 'cpu-community',
    …) are already human-readable, so they go to the summary verbatim.

    `host_cuda` is the CUDA version the pod actually ran on — reported because
    the image tag only sets a floor, so the tag alone doesn't tell you what
    the run proved."""
    if status != want:
        return None
    label = f"{instance} - CUDA {host_cuda}" if instance and host_cuda else instance
    # Only when the run swept more than one tier — otherwise it's noise on
    # every single line.
    if cloud and len(config.CLOUD_TYPES) > 1:
        label = f"{label} - {cloud}" if label else cloud
    inst_str = f" [{label}]" if label else ""
    note_str = f" -- {note}" if note else ""
    return f"  {want:10s} {img}{inst_str}{note_str}"


# Ordering used everywhere a bucket is rendered: worst first, and
# UNVERIFIED above SKIP because "could not tell" is a stronger statement
# than "no capacity".
_STATUS_ORDER = ("FAIL", "UNVERIFIED", "SKIP", "PASS")

_STATUS_ICON = {
    "PASS": "✅ PASS",
    "FAIL": "❌ FAIL",
    "UNVERIFIED": "❓ UNVERIFIED",
    "SKIP": "⚠️ SKIP",
}


def _md_cell(value: str) -> str:
    """Escape a value for a markdown table cell."""
    return (value or "").replace("|", "\\|").replace("\n", " ") or "—"


_CELL_ICON = {"PASS": "✅", "FAIL": "❌", "UNVERIFIED": "❓", "SKIP": "⚠️"}


def _emit_cuda_pivot(results: list[Result]) -> list[str]:
    """One GPU-by-CUDA pivot per cloud tier that produced results.

    A tier gets its own table rather than a column: the same (GPU, CUDA)
    pairing can be tested in both tiers, and merging them into one grid
    would silently drop one of the two outcomes.
    """
    tiers = [c for c in config.CLOUD_TYPES if any(r[6] == c for r in results)]
    if len(tiers) <= 1:
        return _pivot_table(results, "")
    out: list[str] = []
    for tier in tiers:
        out += _pivot_table([r for r in results if r[6] == tier], tier)
    return out


def _pivot_table(results: list[Result], tier: str) -> list[str]:
    """GPU-by-CUDA pivot table, or [] when no CUDA axis was requested.

    A flat list is unreadable at 30+ rows, and the whole point of the axis
    is comparing one GPU across versions — so rows are GPUs, columns are
    CUDA versions.

    Every resolved GPU gets a row, including ones where no version had
    capacity and no pod was ever created. Those come out as a full row of
    `·`, which is the honest answer: "not covered". Leaving them out would
    make an untested GPU indistinguishable from one that doesn't exist.
    """
    attempted = [r for r in results if r[5]]
    if not attempted:
        return []
    versions = sorted(
        {r[5] for r in attempted},
        key=lambda v: tuple(int(p) for p in v.split(".")) if "." in v else (0,),
    )
    # A comma in the label means a multi-candidate SKIP, which can't be a
    # single row — the axis produces one instance per job, so this only
    # guards against a non-axis group sneaking into the same run.
    gpus = sorted({r[3] for r in results if r[3] and ", " not in r[3]})
    cell: dict[tuple[str, str], str] = {}
    for _img, status, _note, inst, _host, req, _cloud in attempted:
        cell[(inst, req)] = _CELL_ICON.get(status, status)
    heading = f"### GPU x CUDA — {tier}" if tier else "### GPU x CUDA"
    out = ["", heading, ""]
    out.append("| GPU | " + " | ".join(f"CUDA {v}" for v in versions) + " |")
    out.append("|" + "|".join(["---"] * (len(versions) + 1)) + "|")
    for gpu in gpus:
        cells = [cell.get((gpu, v), "·") for v in versions]
        out.append(f"| {_md_cell(gpu)} | " + " | ".join(cells) + " |")
    out += [
        "",
        "✅ pass · ❌ fail · ⚠️ skip (pod attempted, no capacity) · "
        "· not attempted (no capacity at planning time)",
        "",
    ]
    return out


def _emit_step_summary(results: list[Result], counts: dict[str, int]) -> None:
    """Append the matrix to $GITHUB_STEP_SUMMARY as a markdown table.

    The stdout matrix is only reachable by downloading the job log, which
    needs repo admin. The step summary renders on the run page for anyone.
    No-op outside Actions; never fatal.
    """
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    images = {r[0] for r in results}
    single = next(iter(images)) if len(images) == 1 else ""
    multi_cloud = len(config.CLOUD_TYPES) > 1
    head = ["Status", "Instance", "CUDA", "Note"]
    if multi_cloud:
        head.insert(2, "Cloud")
    if not single:
        head.insert(1, "Image")
    lines = [
        "## Smoke-test matrix",
        "",
        f"**{counts['PASS']} PASS · {counts['FAIL']} FAIL · "
        f"{counts['UNVERIFIED']} UNVERIFIED · {counts['SKIP']} SKIP**",
        "",
    ]
    if single:
        lines += [f"Image: `{single}`", ""]
    lines += _emit_cuda_pivot(results)
    lines.append("| " + " | ".join(head) + " |")
    lines.append("|" + "|".join(["---"] * len(head)) + "|")
    for want in _STATUS_ORDER:
        for img, status, note, instance, host_cuda, req_cuda, cloud in results:
            if status != want:
                continue
            row = [
                _STATUS_ICON.get(status, status),
                _md_cell(instance),
                _md_cell(host_cuda or req_cuda),
                _md_cell(note),
            ]
            if multi_cloud:
                row.insert(2, _md_cell(cloud))
            if not single:
                row.insert(1, f"`{img}`")
            lines.append("| " + " | ".join(row) + " |")
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except OSError as exc:
        log(f"warn: could not write step summary: {exc}")


def _gpu_id_for(instance: str) -> str:
    """Catalog id ('NVIDIA GeForce RTX 5080') for a single GPU display
    name, or '' for CPU labels, multi-candidate rows and unknown names —
    console template fields are keyed by id, not display name."""
    if not instance or "," in instance or config.is_cpu_instance(instance):
        return ""
    if instance in config.GPU_ID_MAP:
        return config.GPU_ID_MAP[instance]
    lowered = instance.lower()
    for name, gpu_id in config.GPU_ID_MAP.items():
        if name.lower() == lowered:
            return gpu_id
    return ""


def _write_results_json(results: list[Result], counts: dict[str, int]) -> None:
    """Write the matrix to $SMOKE_RESULTS_JSON so CI can keep it as an
    artifact and diff runs against each other. No-op when unset."""
    path = os.environ.get("SMOKE_RESULTS_JSON")
    if not path:
        return
    payload = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "totals": {k: counts[k] for k in _STATUS_ORDER},
        "results": [
            {
                "image": img,
                "status": status,
                "instance": instance,
                "gpu_id": _gpu_id_for(instance),
                "cloud": cloud,
                "cuda": host_cuda,
                "requested_cuda": req_cuda,
                "note": note,
            }
            for img, status, note, instance, host_cuda, req_cuda, cloud
            in results
        ],
    }
    if spend.enabled():
        payload["spend"] = {
            "cap_usd": round(config.SPEND_CAP_USD, 2),
            "spent_usd": round(spend.spent(), 2),
            "reserve_minutes": config.SPEND_RESERVE_MINUTES,
        }
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        log(f"wrote results JSON -> {path}")
    except OSError as exc:
        log(f"warn: could not write results JSON: {exc}")


def _print_cluster_reports() -> None:
    """One check-by-node table per cluster created, under the result lines."""
    if not cluster_report.REPORTS:
        return
    print()
    print(" CLUSTER CHECKS ".center(84, "-"))
    for report in cluster_report.REPORTS:
        print()
        for line in report.render_text():
            print(line)


def _print_fallback_reports() -> None:
    """For every cluster image tested on a single pod instead: why, where,
    and each check's result, with the cluster-only checks shown as not run."""
    if not cluster_report.FALLBACK_REPORTS:
        return
    print()
    print(" SINGLE-POD FALLBACK ".center(84, "-"))
    for report in cluster_report.FALLBACK_REPORTS:
        print()
        for line in report.render_text():
            print(line)


def _warn_host_start_failures(results: list[Result]) -> None:
    """Name the images no host could start, for runs that accept UNVERIFIED.

    A refused pull is usually Runpod's registry token for the private -dev
    repos and clears on a retry, but a missing image or broken registry
    credentials look the same. The release gates fail on UNVERIFIED anyway;
    under ON_SKIP=pass (the catalog sweep) this is the only signal left."""
    images = sorted({
        img for img, status, note, *_rest in results
        if status == "UNVERIFIED" and HOST_START_FAILURE_NOTE in note
    })
    if images:
        print()
        print(
            f"::warning::{len(images)} image(s) never started on any host "
            "(image pull refused or host error). This run stays green under "
            "ON_SKIP=pass, but a missing image or broken registry "
            "credentials produce the same error: " + ", ".join(images)
        )


def _print_summary(results: list[Result]) -> int:
    """Print the SUMMARY block and return the exit code.

    FAIL is ALWAYS fatal (exit 1) — a broken container is never something
    we want to slip past CI.

    UNVERIFIED (the host stopped the check — an SSH endpoint that never
    answered, an image pull the host was refused, no container logs — so we
    could not tell a host problem from a broken image) is fatal
    too, EXCEPT under `ON_SKIP=pass`. Only the catalog sweep sets that, and
    it deliberately accepts dozens of flaky hosts per run; every release
    gate uses 'warn' or 'fail', where an image we could not verify must not
    ship. It is counted and printed separately from SKIP either way, so the
    reason is never mistaken for a capacity gap.

    For SKIPs (test never actually ran against the image) the behaviour
    is driven by `config.ON_SKIP`:
      'fail' (default) → exit 1 + `::error::` GitHub annotation
      'warn'           → exit 0 + `::warning::` GitHub annotation
                         (job stays green but the run shows a yellow
                         warning bubble in the PR check tab — useful when
                         capacity-shortage shouldn't block PRs but you
                         still want a visible signal)
      'pass'           → exit 0, no annotation (legacy lenient mode)

    A run with BOTH FAIL and SKIP exits 1 with the FAIL annotation; the
    SKIP count is already visible in the totals line so we don't double-
    annotate."""
    print()
    print("=" * 84)
    print(" SUMMARY ".center(84, "="))
    print("=" * 84)
    counts: dict[str, int] = defaultdict(int)
    for _img, status, _note, _instance, _host_cuda, _req, _cloud in results:
        counts[status] += 1
    print(
        f"totals: {counts['PASS']} PASS, "
        f"{counts['FAIL']} FAIL, "
        f"{counts['UNVERIFIED']} UNVERIFIED, "
        f"{counts['SKIP']} SKIP\n"
    )
    for want in _STATUS_ORDER:
        for img, status, note, instance, host_cuda, req_cuda, cloud in results:
            line = _format_result_line(
                want, img, status, note, instance, host_cuda or req_cuda, cloud
            )
            if line is not None:
                print(line)
    _print_cluster_reports()
    _print_fallback_reports()

    if spend.enabled():
        print(
            f"\nspend: ~${spend.spent():.2f} of ${config.SPEND_CAP_USD:.2f} "
            "cap (catalog $/hr x pod lifetime)"
        )

    _emit_step_summary(results, counts)
    _write_results_json(results, counts)

    if counts["FAIL"] > 0:
        return 1
    # Zero rows means no image was ever attempted, so there is nothing to
    # have passed. Planning is supposed to record a SKIP for every gap, but
    # this is the backstop: a future gap must not read as success, and
    # ON_SKIP has no say because not even a SKIP was produced.
    if not results:
        print()
        print(
            "::error::no image was tested — planning produced zero jobs and "
            "zero result rows. This is a harness bug or a manifest that "
            "matched nothing; either way nothing was validated."
        )
        return 1
    if counts["UNVERIFIED"] > 0 and config.ON_SKIP != "pass":
        print()
        print(
            f"::error::{counts['UNVERIFIED']} image(s) UNVERIFIED — after "
            "every retry round the host still could not run the check (SSH "
            "endpoint never answered, image pull refused, or no container "
            "logs), so a host problem and a broken image cannot be told "
            "apart. Re-run to find out; set ON_SKIP=pass to accept "
            "unverified rows, as the catalog sweep does."
        )
        return 1
    if config.ON_SKIP == "pass":
        _warn_host_start_failures(results)
    quota_skips = sorted({
        img for img, status, note, *_rest in results
        if status == "SKIP" and ACCOUNT_GPU_QUOTA_NOTE in note
    })
    if quota_skips:
        msg = (
            f"{len(quota_skips)} image(s) not tested because the account's GPU "
            "quota stayed reached through every retry round — not a Runpod "
            "capacity gap. Free GPUs on the CI account or raise its quota, "
            "then re-run: " + ", ".join(quota_skips)
        )
        print()
        if config.ON_SKIP == "pass":
            print(f"::warning::{msg}")
        else:
            # Under 'warn' a capacity SKIP keeps the release going; an untested
            # image must not ship on a quota that nobody is told about.
            print(f"::error::{msg}")
            return 1
    if counts["SKIP"] == 0 or config.ON_SKIP == "pass":
        return 0

    # SKIPs happened and the operator wants to be told. Annotate +
    # decide exit code based on the mode.
    msg = (
        f"{counts['SKIP']} image(s) SKIPped — no real validation "
        "happened. Runpod had no capacity on every candidate instance "
        "type, or every candidate landed on a stuck host, even after "
        f"{config.SKIP_RETRIES} retry round(s) (SKIP_RETRIES). "
        "Set ON_SKIP=pass to silence this, ON_SKIP=warn to keep the "
        "job green with a warning, or ON_SKIP=fail (default) to make "
        "it fatal."
    )
    print()
    if config.ON_SKIP == "warn":
        print(f"::warning::{msg}")
        return 0
    # 'fail' — also the safe default for any unknown value (coerced
    # in config._coerce_on_skip).
    print(f"::error::{msg}")
    return 1


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> int:
    manifest_path, group_filter = _parse_args()

    rc = _check_prereqs(manifest_path)
    if rc is not None:
        return rc

    rc = _init_registry_auth()
    if rc is not None:
        return rc

    manifest = parse_manifest(manifest_path)
    try:
        _apply_manifest_overrides(manifest)
    except ValueError as exc:
        log(f"error: {exc}")
        return 1

    results: list[Result] = []
    jobs = _plan_all_clouds(manifest, group_filter, results)
    started = time.monotonic()
    _run_jobs(jobs, results)
    _run_cluster_pod_fallback(
        manifest, group_filter, results, waited_s=time.monotonic() - started,
    )

    return _print_summary(results)


FALLBACK_NOTE = (
    "single-pod fallback, no Instant Cluster capacity; multi-node checks "
    "not run (see SINGLE-POD FALLBACK)"
)


def _cluster_pod_fallback_jobs(
    manifest: dict[str, dict],
    group_filter: Optional[str],
    results: list[Result],
    waited_s: float = 0.0,
) -> tuple[list[Job], list[int], list[cluster_report.FallbackReport]]:
    """Pod jobs for every cluster-group image that ended SKIP, and the
    indexes of the SKIP rows they replace. Flips those groups to pod groups.

    A cluster group only SKIPs when no candidate had capacity, after every
    retry. Its manifest carries no per-pod budget (cluster pricing differs),
    so the candidates come from the CLUSTER_POD_FALLBACK_* filters."""
    jobs: list[Job] = []
    replaced: list[int] = []
    reports: list[cluster_report.FallbackReport] = []
    cloud = config.CLOUD_TYPES[0]
    rounds = 1 + (config.SKIP_RETRIES if config.ON_SKIP != "pass" else 0)
    for group, contents in manifest.items():
        if group_filter and group != group_filter:
            continue
        if not config.GROUP_CLUSTER.get(group, False):
            continue
        images = set(contents.get("images", []))
        skipped = [
            i for i, r in enumerate(results) if r[0] in images and r[1] == "SKIP"
        ]
        if not skipped:
            continue
        pod_config = {
            key: value for key, value in contents.items()
            if key not in ("instances", "check_all_gpu")
        }
        pod_config.update(
            max_price_per_hour=config.CLUSTER_POD_FALLBACK_MAX_PRICE,
            min_vram_gb=config.CLUSTER_POD_FALLBACK_MIN_VRAM_GB,
            manufacturer=contents.get("manufacturer") or "Nvidia",
        )
        config.GROUP_CLUSTER[group] = False
        instances = resolve_instances(group, pod_config)
        if not instances:
            config.GROUP_CLUSTER[group] = True
            log(
                f"::warning::group '{group}': no Instant Cluster capacity and no "
                "pod GPU matches the fallback filters "
                f"(<= ${config.CLUSTER_POD_FALLBACK_MAX_PRICE}/hr, "
                f">= {config.CLUSTER_POD_FALLBACK_MIN_VRAM_GB} GB)"
            )
            continue
        types = cluster_types_for(group)
        nodes = config.GROUP_CLUSTER_NODES.get(group, config.DEFAULT_CLUSTER_NODES)
        log(
            f"::warning::group '{group}': no {nodes}-node Instant Cluster "
            f"({', '.join(types)}) in {rounds} round(s) over "
            f"{waited_s / 60:.0f} min; testing {len(skipped)} image(s) on ONE "
            f"pod instead, cheapest first ({', '.join(instances[:4])}"
            f"{', ...' if len(instances) > 4 else ''}). Head node, Grafana, "
            "Prometheus across nodes and Slurm are NOT verified by this run."
        )
        for i in skipped:
            jobs.append((results[i][0], group, instances, "", cloud))
            replaced.append(i)
            reports.append(cluster_report.FallbackReport(
                results[i][0], tried=results[i][3], cluster_types=types,
                node_count=nodes, rounds=rounds, waited_s=waited_s,
            ))
    return jobs, replaced, reports


def _run_cluster_pod_fallback(
    manifest: dict[str, dict],
    group_filter: Optional[str],
    results: list[Result],
    waited_s: float = 0.0,
) -> None:
    """With CLUSTER_POD_FALLBACK=1, re-test cluster images that found no
    cluster capacity on one pod, replacing their SKIP rows in place."""
    if not config.CLUSTER_POD_FALLBACK:
        return
    if len(config.CLOUD_TYPES) > 1 and config.CLOUD_TYPE != config.CLOUD_TYPES[0]:
        config.CLOUD_TYPE = config.CLOUD_TYPES[0]
        _init_gpu_catalog()
    jobs, replaced, reports = _cluster_pod_fallback_jobs(
        manifest, group_filter, results, waited_s,
    )
    if not jobs:
        return
    print()
    bar = "=" * 20
    log(f"{bar} single-pod fallback: {len(jobs)} job(s) {bar}")
    fallback: list[Result] = []
    _run_jobs(jobs, fallback)
    for i, new, report, job in zip(replaced, fallback, reports, jobs):
        note = f"{FALLBACK_NOTE}; {new[2]}" if new[2] else FALLBACK_NOTE
        results[i] = (new[0], new[1], note, *new[3:])
        report.finish(new[1], new[2], pod_run(job[0], job[1]))
        cluster_report.FALLBACK_REPORTS.append(report)


def _plan_all_clouds(
    manifest: dict[str, dict],
    group_filter: Optional[str],
    results: list[Result],
) -> list[Job]:
    """Plan every requested cloud tier, then cap the combined job list.

    Planning is per tier because the catalog's CUDA versions, availability
    and prices are all scoped to one; execution is shared so both tiers use
    the same worker pool. MAX_CUDA_COMBOS applies to the total, so a
    two-tier sweep can't quietly double the pod count.
    """
    if len(config.CLOUD_TYPES) > 1:
        log(f"cloud tiers to sweep, in order: {', '.join(config.CLOUD_TYPES)}")
    jobs: list[Job] = []
    for cloud in config.CLOUD_TYPES:
        config.CLOUD_TYPE = cloud
        if len(config.CLOUD_TYPES) > 1:
            print()
            log(f"---------- planning cloud: {cloud} ----------")
        _init_gpu_catalog()
        spend.record_prices(cloud, config.GPU_CATALOG)
        resolved = _resolve_all_instances(manifest)
        _warn_unknown_instances(resolved)
        _warn_unviable_cuda_axis(manifest, resolved)
        _log_budget_picks(manifest, resolved)
        jobs += _build_jobs(manifest, resolved, group_filter, results, cloud)
    if config.DEDUPE_CLOUD_TIERS and len(config.CLOUD_TYPES) > 1:
        jobs = _dedupe_cloud_tiers(jobs, results)
    if spend.enabled():
        jobs = _spread_cuda_versions(jobs)
        _log_spend_plan(jobs)
    return _cap_jobs(jobs)


def _dedupe_cloud_tiers(jobs: list[Job], results: list[Result]) -> list[Job]:
    """Keep one job per (image, candidates, CUDA pin) across cloud tiers.

    Tiers are planned in VALID_CLOUDS order, so the first job seen is the
    SECURE one. A GPU the first tier couldn't cover left a "GPU not covered"
    SKIP row behind; once a later tier plans a job for it that row is noise,
    and it is dropped.
    """
    seen: set[tuple] = set()
    kept: list[Job] = []
    for job in jobs:
        img, _group, insts, cuda_pin, _cloud = job
        key = (img, tuple(insts), cuda_pin)
        if key in seen:
            continue
        seen.add(key)
        kept.append(job)
    planned = {(img, insts[0]) for img, _g, insts, _p, _c in kept if len(insts) == 1}
    before = len(results)
    results[:] = [
        r for r in results
        if not (
            r[1] == "SKIP"
            and r[2].startswith("GPU not covered")
            and (r[0], r[3]) in planned
        )
    ]
    if len(kept) < len(jobs) or len(results) < before:
        log(
            f"cloud tiers deduplicated: {len(jobs) - len(kept)} job(s) already "
            f"planned in an earlier tier, {before - len(results)} "
            "'not covered' row(s) covered by a later tier"
        )
    return kept


def _spread_cuda_versions(jobs: list[Job]) -> list[Job]:
    """Order jobs so a spend cap cuts the least informative ones.

    Each (image, GPU) gets its newest CUDA version first, then every pair
    gets its second version, and so on. Within one depth, GPUs go in the
    order they were listed (the sweep config's priority order) and every
    image gets that GPU before any image gets the next one. Jobs run in this
    order and a pod that doesn't fit the cap is never created, so the cap
    trims CUDA depth first, then the lowest-priority GPUs — never whole
    families that happened to come last in the manifest.
    """
    depth: dict[tuple, int] = defaultdict(int)
    gpu_rank: dict[tuple, int] = {}
    ranked = []
    for index, job in enumerate(jobs):
        gpus = tuple(job[2])
        gpu_rank.setdefault(gpus, len(gpu_rank))
        key = (job[0], gpus)
        ranked.append((depth[key], gpu_rank[gpus], index, job))
        depth[key] += 1
    return [r[-1] for r in sorted(ranked, key=lambda r: r[:3])]


def _log_spend_plan(jobs: list[Job]) -> None:
    """Say up front whether the cap is going to bite."""
    pairs = [(insts[0], cloud) for _i, _g, insts, _p, cloud in jobs if insts]
    worst = spend.estimate(pairs)
    cap = config.SPEND_CAP_USD
    log(
        f"spend cap ${cap:.2f}: {len(jobs)} pod(s) planned, worst-case hold "
        f"${worst:.2f} at {config.SPEND_RESERVE_MINUTES:g} min each"
    )
    if worst > cap:
        log(
            "::notice::the planned pods exceed the spend cap if every one "
            "lands; jobs that no longer fit are recorded as SKIP (spend cap) "
            "— untested, not failed"
        )


if __name__ == "__main__":
    sys.exit(main())
