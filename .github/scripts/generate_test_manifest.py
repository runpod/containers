#!/usr/bin/env python3
"""Generate a test manifest YAML for tests/test_images.py.

Reads a JSON array of image refs (as produced by .github/actions/image-name)
and groups them into one or more manifest groups. The `profile` argument
picks the **grouping strategy**, not an image kind:

  base  Split refs into two groups by tag content:
          base_cpu : refs whose tag has NO GPU markers (run on CPU pod)
          base_gpu : refs with cuda / pytorch / py / rocm markers
        Used by runpod/base which builds both CPU- and GPU-targeted tags
        in a single matrix.
  gpu   All refs into a single `base_gpu` group with the budget / vRAM /
        manufacturer filter applied. Used by every pure-GPU workflow
        (autoresearch, pytorch, rocm) since they don't need the CPU
        split.

Note: the manifest group name is informational only. tests/runpod_smoke
selects the per-image functional check (nvidia-smi vs torch.cuda vs
rocm-smi vs skip) from the **image ref itself**, not from the group name.

Usage:
    generate_test_manifest.py --profile base \\
        --refs '["docker.io/runpod/base:1.0.6-...-ubuntu2404", ...]' \\
        --budget 1.0 \\
        --output manifest.yaml
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import sys
from pathlib import Path

# A tag is treated as GPU iff it contains any of these (case-insensitive)
# substrings. Matches our actual tag conventions:
#   runpod/base:...-cuda1281-ubuntu2404                  -> cuda
#   runpod/base:...-rocm644-ubuntu2404-py312-pytorch260  -> rocm, py, pytorch
#   runpod/pytorch:...-cuda1281-py3.10-pytorch251-...    -> cuda, py, pytorch
# CPU base images carry only ubuntu+suffix, none of these substrings.
GPU_TAG_PATTERN = re.compile(r"(cuda|pytorch|py|rocm)", re.IGNORECASE)


def is_gpu_ref(ref: str) -> bool:
    """A ref is GPU iff its tag (post-colon) contains a GPU marker."""
    _, _, tag = ref.rpartition(":")
    return bool(GPU_TAG_PATTERN.search(tag))


def render_yaml(groups: dict) -> str:
    """Hand-rolled YAML emitter so the runner doesn't need PyYAML.

    Output shape matches tests/test_images.py's minimal YAML parser, which
    is strict about indentation: 4 spaces for list keys / scalar keys
    inside a group, then a bare `- value` for list items also at 4 spaces.
    Don't change this without also relaxing parse_manifest() in test_images.py.

    Strings are unquoted — safe for our values which are image refs,
    instance names, floats, and single-word manufacturer names.
    Booleans are emitted as the lowercase `true`/`false` literals
    test_images.py's parser recognises.
    """
    lines: list[str] = []
    for grp_name, body in groups.items():
        lines.append(f"{grp_name}:")
        lines.append("    images:")
        for img in body["images"]:
            lines.append(f"    - {img}")
        if "instances" in body:
            lines.append("    instances:")
            for inst in body["instances"]:
                lines.append(f"    - {inst}")
        for key in (
            "max_price_per_hour",
            "min_vram_gb",
            "manufacturer",
            "min_cuda_version",
            "test_jupyter",
            "test_torch_packages",
            "check_all_gpu",
            "test_comfyui",
            "test_comfyui_functional",
            "test_comfyui_manager",
            "test_vllm",
            "test_pip_check",
            "test_ca_certs",
            "min_ca_certs_version",
            "test_python_tls",
            "python_tls_venv",
            "test_uv",
            "test_virtualenv",
            "test_python_path",
            "test_autoresearch",
            "cluster",
            "cluster_nodes",
            "cluster_gpus_per_node",
            "test_burn",
            "test_blender",
            "test_dcgm_exporter",
            "test_ray",
        ):
            if key in body:
                val = body[key]
                if isinstance(val, bool):
                    val = "true" if val else "false"
                lines.append(f"    {key}: {val}")
        if body.get("test_ports"):
            lines.append("    test_ports:")
            for port in body["test_ports"]:
                # Quote `<port>/<path>` entries so YAML keeps them as strings.
                value = f'"{port}"' if "/" in str(port) else port
                lines.append(f"    - {value}")
        for list_key in ("pip_check_allow", "revoked_ca_names", "cluster_types"):
            if body.get(list_key):
                lines.append(f"    {list_key}:")
                for entry in body[list_key]:
                    lines.append(f"    - {entry}")
        # cuda_versions is either the literal `all` or a list of X.Y
        # versions; the scalar form goes through the key loop above.
        if isinstance(body.get("cuda_versions"), list):
            lines.append("    cuda_versions:")
            for version in body["cuda_versions"]:
                lines.append(f"    - {version}")
        elif body.get("cuda_versions"):
            lines.append(f"    cuda_versions: {body['cuda_versions']}")
        # exclude_instances is a list, emitted at the bottom of the group so
        # it's visually grouped with other "filter" options. Patterns are
        # double-quoted to keep glob-leading characters ('*', '?') safe from
        # any stricter YAML parser that might consume this file later.
        if body.get("exclude_instances"):
            lines.append("    exclude_instances:")
            for pat in body["exclude_instances"]:
                lines.append(f'    - "{pat}"')
    return "\n".join(lines) + "\n"


def split_by_scoped_excludes(
    refs: list[str],
    scoped_excludes: list[tuple[str, list[str]]],
) -> list[tuple[list[str], list[str]]]:
    """Partition `refs` by the extra exclude patterns each one picks up.

    Every (ref_glob, patterns) rule whose glob matches a ref contributes
    its patterns to that ref; refs that end up with the same pattern list
    share a partition. Returns (extra_patterns, refs) pairs in order of
    first appearance, so the output is stable for a given input.
    """
    partitions: dict[tuple[str, ...], list[str]] = {}
    for ref in refs:
        extra: list[str] = []
        for ref_glob, patterns in scoped_excludes:
            if fnmatch.fnmatchcase(ref, ref_glob):
                extra.extend(p for p in patterns if p not in extra)
        partitions.setdefault(tuple(extra), []).append(ref)
    return [(list(extra), group) for extra, group in partitions.items()]


def build_groups(
    profile: str,
    refs: list[str],
    *,
    budget: float,
    min_vram_gb: int,
    manufacturer: str,
    test_jupyter: bool = False,
    test_torch_packages: bool = False,
    test_ports: list[str] | None = None,
    test_comfyui: bool = False,
    test_comfyui_functional: bool = False,
    test_comfyui_manager: bool = False,
    test_vllm: bool = False,
    test_pip_check: bool = False,
    pip_check_allow: list[str] | None = None,
    test_ca_certs: bool = False,
    min_ca_certs_version: str = "",
    test_python_tls: bool = False,
    python_tls_venv: str = "",
    revoked_ca_names: list[str] | None = None,
    test_uv: bool = False,
    test_virtualenv: bool = False,
    test_python_path: bool = False,
    test_autoresearch: bool = False,
    test_burn: bool = False,
    test_blender: bool = False,
    test_dcgm_exporter: bool = False,
    test_ray: bool = False,
    check_all_gpu: bool = False,
    instances: list[str] | None = None,
    exclude_instances: list[str] | None = None,
    scoped_excludes: list[tuple[str, list[str]]] | None = None,
    min_cuda_version: str | None = None,
    cuda_versions: list[str] | None = None,
    explicit_budget: bool = False,
    cluster_nodes: int = 2,
    cluster_gpus_per_node: int = 0,
    cluster_types: list[str] | None = None,
) -> dict:
    """Build the manifest dict for `profile`.

    `test_jupyter` is opt-in (default off). When true, every group emitted
    here gets `test_jupyter: true`, which tells tests/test_images.py to
    expose 8888/http, set JUPYTER_PASSWORD, and run the in-pod + public-
    proxy Jupyter probes. Only enable this when the underlying images
    actually use container-template/start.sh (runpod/base, runpod/pytorch,
    runpod/autoresearch). An image with its own entrypoint would fail
    the probe.

    `test_torch_packages` is likewise opt-in. It extends the CUDA check
    with torchvision, torchaudio and torchcodec operations, and makes
    those packages mandatory — enable it only where the image is supposed
    to carry them (runpod/pytorch and its -cluster layer), not for images
    that ship torch alone.

    `exclude_instances` is a list of fnmatch-style patterns (e.g.
    '*Blackwell*') that test_images.py subtracts from each group's
    candidate pool. Use to block known-bad image/GPU pairings — e.g.
    PyTorch ≤ 2.6 wheels have no kernels for sm_100/sm_120, so any test
    landing on a Blackwell host fails with 'no kernel image is available
    for execution on the device'.

    `scoped_excludes` is a list of (ref_glob, patterns) rules that narrow
    such a block to the refs it is actually needed for. A block in
    `exclude_instances` covers the whole group, so one bad image/GPU
    pairing would otherwise cost that GPU for every image in the run.
    GPU refs matching a rule's glob move into their own group with the
    rule's patterns appended to its exclusions; refs matching no rule stay
    in the usual group under the usual name. CPU refs are never split —
    they don't select GPUs, and 'base_cpu' is a name the harness keys on.

    `cuda_versions` turns on the GPU x CUDA axis: `['all']` tests every
    version each GPU reports capacity for, an explicit list tests just
    those. Each version becomes its own job and is pinned with
    `gpu.allowedCudaVersions`, so it supersedes `min_cuda_version` — the
    API rejects both fields on one request.

    `min_cuda_version` is the floor CUDA driver version (X.Y) the pod's
    host driver must support. test_images.py only consults this for
    images whose tag has no embedded CUDA marker (opaque upstream tags
    such as `25.11`); for runpod/* tags it's derived from the tag itself.
    Use this for an image whose torch is built against e.g. CUDA 13.0 and
    refuses to run on hosts with a 12.x driver.
    """
    exclude_instances = list(exclude_instances or [])
    instances = list(instances or [])
    test_ports = list(test_ports or [])
    cuda_versions = list(cuda_versions or [])
    wants_allowed_cuda = any(v.strip().lower() == "allowed" for v in cuda_versions)
    wants_all_cuda = wants_allowed_cuda or any(
        v.strip().lower() == "all" for v in cuda_versions
    )

    if instances and check_all_gpu:
        raise ValueError(
            "instances and check_all_gpu are mutually exclusive: an explicit "
            "list wins over catalog selection, so passing both silently "
            "ignores one of them"
        )

    def _decorate(body: dict, *, gpu_group: bool) -> dict:
        if gpu_group and instances:
            # An explicit list wins over catalog selection in
            # instances.resolve_instances, so the budget / vRAM / vendor
            # filters would be dead weight in the manifest.
            body["instances"] = list(instances)
        elif gpu_group:
            if check_all_gpu:
                body["check_all_gpu"] = True
                # A matrix run means EVERY GPU by default — no price filter.
                # A budget is honoured only when the caller passed one
                # explicitly, as a deliberate way to trim an expensive sweep.
                if explicit_budget:
                    body["max_price_per_hour"] = budget
            else:
                body["max_price_per_hour"] = budget
            body["min_vram_gb"] = min_vram_gb
            body["manufacturer"] = manufacturer
        if test_jupyter:
            body["test_jupyter"] = True
        if test_torch_packages:
            body["test_torch_packages"] = True
        if test_ports:
            body["test_ports"] = list(test_ports)
        if test_comfyui:
            body["test_comfyui"] = True
        if test_comfyui_functional:
            body["test_comfyui_functional"] = True
        if test_comfyui_manager:
            body["test_comfyui_manager"] = True
        if test_vllm:
            body["test_vllm"] = True
        if test_pip_check:
            body["test_pip_check"] = True
            if pip_check_allow:
                body["pip_check_allow"] = list(pip_check_allow)
        if test_ca_certs:
            body["test_ca_certs"] = True
            if min_ca_certs_version:
                body["min_ca_certs_version"] = min_ca_certs_version
        if test_python_tls:
            body["test_python_tls"] = True
            if python_tls_venv:
                body["python_tls_venv"] = python_tls_venv
        if (test_ca_certs or test_python_tls) and revoked_ca_names:
            body["revoked_ca_names"] = list(revoked_ca_names)
        if test_uv:
            body["test_uv"] = True
        if test_virtualenv:
            body["test_virtualenv"] = True
        if test_python_path:
            body["test_python_path"] = True
        if test_autoresearch:
            body["test_autoresearch"] = True
        if test_burn:
            body["test_burn"] = True
        if test_blender:
            body["test_blender"] = True
        if test_dcgm_exporter:
            body["test_dcgm_exporter"] = True
        if test_ray:
            body["test_ray"] = True
        if exclude_instances:
            body["exclude_instances"] = list(exclude_instances)
        if gpu_group and wants_allowed_cuda:
            body["cuda_versions"] = "allowed"
        elif gpu_group and wants_all_cuda:
            body["cuda_versions"] = "all"
        elif gpu_group and cuda_versions:
            body["cuda_versions"] = list(cuda_versions)
        # The floor is meaningless once exact versions are pinned, and
        # sending both makes the API reject the create outright. `allowed`
        # is the exception: the harness reads it as the axis floor for
        # tags without a CUDA marker and never sends it to the API.
        if min_cuda_version and (
            wants_allowed_cuda
            or not (gpu_group and (wants_all_cuda or cuda_versions))
        ):
            body["min_cuda_version"] = min_cuda_version
        return body

    def _gpu_groups(gpu_refs: list[str]) -> dict:
        # Refs that picked up no scoped patterns keep the plain 'base_gpu'
        # name, so callers without scoped rules see the manifest unchanged.
        # The name is informational; the scoped ones are just numbered.
        groups: dict = {}
        scoped_n = 0
        for extra, group_refs in split_by_scoped_excludes(
            gpu_refs, scoped_excludes or []
        ):
            body = _decorate({"images": group_refs}, gpu_group=True)
            if not extra:
                groups["base_gpu"] = body
                continue
            merged = list(body.get("exclude_instances", []))
            merged.extend(p for p in extra if p not in merged)
            body["exclude_instances"] = merged
            scoped_n += 1
            groups[f"base_gpu_scoped{scoped_n}"] = body
        return groups

    if profile == "base":
        # Split refs into CPU- vs GPU-targeted images by tag content.
        # CPU images: the harness picks a CPU flavor from
        #   GET /v2/catalog/cpus, so CPU groups carry no `instances:` or
        #   `max_price_per_hour:` field.
        # GPU images: tested with the normal --gpu-id flow and budget filter.
        cpu = [r for r in refs if not is_gpu_ref(r)]
        gpu = [r for r in refs if is_gpu_ref(r)]
        groups: dict = {}
        if cpu:
            groups["base_cpu"] = _decorate({"images": cpu}, gpu_group=False)
        if gpu:
            groups.update(_gpu_groups(gpu))
        return groups

    if profile == "gpu":
        # Pure GPU workflow: every ref goes into one group with the budget
        # filter. The functional check (nvidia-smi vs torch.cuda vs rocm-smi)
        # is picked from the IMAGE REF by runpod_smoke.checks, so the group
        # name 'base_gpu' is purely conventional here.
        return _gpu_groups(refs)

    if profile == "cluster":
        # Instant Cluster: one cluster per image (head node-0 + workers),
        # run by tests/runpod_smoke/cluster_runner.py. Candidates are the
        # explicit instances, else every GPU type the cluster catalog
        # offers — the per-pod budget / vRAM filters don't apply.
        body: dict = {"images": refs, "cluster": True, "cluster_nodes": cluster_nodes}
        if cluster_gpus_per_node:
            body["cluster_gpus_per_node"] = cluster_gpus_per_node
        if cluster_types:
            body["cluster_types"] = list(cluster_types)
        if instances:
            body["instances"] = list(instances)
        return {"pytorch_cluster": _decorate(body, gpu_group=False)}

    raise ValueError(f"unknown profile: {profile!r}")


def _scoped_exclude_spec(value: str) -> tuple[str, list[str]]:
    """Parse a `--exclude-instance-for` arg: 'REF_GLOB: PATTERN, PATTERN'.

    Split on the LAST colon, since a ref glob may carry the image's own
    colon ('runpod/pytorch:*-torch260-*') while GPU display names never
    contain one.
    """
    ref_glob, sep, rest = value.rpartition(":")
    ref_glob = ref_glob.strip()
    patterns = [p.strip() for p in rest.split(",") if p.strip()]
    if not sep or not ref_glob or not patterns:
        raise argparse.ArgumentTypeError(
            f"{value!r}: expected 'REF_GLOB: PATTERN[, PATTERN...]'"
        )
    return ref_glob, patterns


def _port_spec(value: str) -> str:
    """Validate a `--test-port` arg: `<port>` or `<port>/<path>`."""
    port_text, sep, _path = value.partition("/")
    try:
        port = int(port_text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{value!r}: port must be an integer, optionally '<port>/<path>'"
        )
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"{value!r}: port out of range 1-65535")
    return value if sep else str(port)


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument(
        "--profile",
        required=True,
        choices=["base", "gpu", "cluster"],
    )
    ap.add_argument(
        "--refs",
        required=True,
        help="JSON array of image refs (output of .github/actions/image-name)",
    )
    ap.add_argument(
        "--budget",
        type=float,
        default=None,
        help=(
            "Max USD/hr for GPU instance selection (default: 1.0). Ignored "
            "under --check-all-gpu unless passed explicitly, since a matrix "
            "run is meant to cover every GPU."
        ),
    )
    ap.add_argument(
        "--min-vram-gb",
        type=int,
        default=16,
        help="Min GPU vRAM filter for budget mode (default: 16)",
    )
    ap.add_argument(
        "--manufacturer",
        default="Nvidia",
        help="GPU manufacturer filter for budget mode (default: Nvidia)",
    )
    ap.add_argument(
        "--test-jupyter",
        action="store_true",
        help=(
            "Emit `test_jupyter: true` for every produced group so "
            "test_images.py exposes 8888/http, sets JUPYTER_PASSWORD, and "
            "runs the in-pod + public-proxy Jupyter probes. "
            "Off by default — enable per CI step."
        ),
    )
    ap.add_argument(
        "--test-torch-packages",
        action="store_true",
        help=(
            "Emit `test_torch_packages: true` for every produced group so "
            "the CUDA check also exercises torchvision, torchaudio and "
            "torchcodec. Only for images that ship them — a missing "
            "package fails the check. Off by default."
        ),
    )
    ap.add_argument(
        "--test-port",
        action="append",
        default=[],
        type=_port_spec,
        metavar="PORT[/PATH]",
        help=(
            "HTTP port to expose and probe, optionally with a path to hit, "
            "e.g. 80 or 80/health. Repeat for multiple ports."
        ),
    )
    ap.add_argument("--test-comfyui", action="store_true")
    ap.add_argument("--test-comfyui-functional", action="store_true")
    ap.add_argument("--test-comfyui-manager", action="store_true")
    ap.add_argument(
        "--test-vllm", action="store_true",
        help="runpod/vllm-openai: auth gate and one completion via the proxy",
    )
    ap.add_argument(
        "--test-pip-check",
        action="store_true",
        help=(
            "Emit `test_pip_check: true` so the pod runs `pip check` and "
            "fails on any dependency conflict not listed in "
            "--pip-check-allow. Catches a bumped pin that no longer "
            "satisfies something else already in the image."
        ),
    )
    ap.add_argument(
        "--pip-check-allow",
        action="append",
        default=[],
        metavar="SUBSTRING",
        help=(
            "Substring of a `pip check` line to accept rather than fail on. "
            "For conflicts inherited from a vendor base image. Repeat per "
            "accepted conflict; keep each one narrow enough that a new "
            "conflict in the same package still fails."
        ),
    )
    ap.add_argument(
        "--test-ca-certs",
        action="store_true",
        help=(
            "Emit `test_ca_certs: true` so the pod proves no revoked CA "
            "root is still trusted in the SYSTEM store, and that HTTPS "
            "still validates against it. Shell-only, so it is safe for "
            "images without Python."
        ),
    )
    ap.add_argument(
        "--min-ca-certs-version",
        default="",
        metavar="VERSION",
        help=(
            "dpkg version floor for the installed ca-certificates package, "
            "e.g. '20260816'. Asserts the patched package actually reached "
            "the image — an --only-upgrade that found nothing exits 0 and "
            "otherwise looks like success. Requires --test-ca-certs."
        ),
    )
    ap.add_argument(
        "--test-python-tls",
        action="store_true",
        help=(
            "Emit `test_python_tls: true` for the same check against the "
            "certifi bundle, which is the store pip and requests use. "
            "Separate flag because upgrading the system store does not "
            "touch certifi, and not every image ships Python."
        ),
    )
    ap.add_argument(
        "--python-tls-venv",
        default="",
        metavar="PATH",
        help=(
            "Path to an `activate` script sourced before the certifi "
            "check, for images whose application runs in its own "
            "virtualenv (ComfyUI). Empty = system interpreter."
        ),
    )
    ap.add_argument(
        "--revoked-ca-name",
        action="append",
        default=[],
        metavar="NAME",
        help=(
            "CA subject substring that must NOT be trusted, matched "
            "case-insensitively. Repeat per root family. Empty = the "
            "default list in tests/runpod_smoke/checks.py."
        ),
    )
    ap.add_argument(
        "--test-uv",
        action="store_true",
        help=(
            "Emit `test_uv: true`: exactly one uv on PATH, no pip-installed "
            "copy shadowing it, and a real resolve. Guards the removal of "
            "a pip-installed uv a parent image may ship."
        ),
    )
    ap.add_argument(
        "--test-virtualenv",
        action="store_true",
        help=(
            "Emit `test_virtualenv: true`: create a virtualenv with every "
            "python3.X the image ships. For runpod/base, which pins one "
            "virtualenv version across three interpreters."
        ),
    )
    ap.add_argument(
        "--test-python-path",
        action="store_true",
        help=(
            "Emit `test_python_path: true`: apt's dist-packages is on sys.path "
            "for the system python3 only, and python3 is the same interpreter "
            "as python. For runpod/base."
        ),
    )
    ap.add_argument(
        "--test-autoresearch",
        action="store_true",
        help=(
            "Emit `test_autoresearch: true`: run autoresearch's train.py end "
            "to end on a short time budget, so a broken image or dep bump is "
            "caught. For runpod/autoresearch only."
        ),
    )
    ap.add_argument(
        "--test-burn",
        action="store_true",
        help=(
            "Emit `test_burn: true`: run the Burn starter's matmul on the "
            "CUDA and Vulkan backends and compare it with the CPU. For "
            "runpod/burn only."
        ),
    )
    ap.add_argument(
        "--test-blender",
        action="store_true",
        help=(
            "Emit `test_blender: true`: render on OptiX and EEVEE, call the "
            "MCP endpoint with the test token, and run the Serverless "
            "handler. For runpod/blender only."
        ),
    )
    ap.add_argument(
        "--test-dcgm-exporter",
        action="store_true",
        help=(
            "Emit `test_dcgm_exporter: true`: scrape the in-pod dcgm-exporter "
            "on :9400 and require the series the Grafana dashboards read, "
            "with a hostname label. For runpod/pytorch-cluster only."
        ),
    )
    ap.add_argument(
        "--test-ray",
        action="store_true",
        help=(
            "Emit `test_ray: true`: start a one-node Ray head in the pod, run "
            "a num_gpus=1 torch CUDA task through it and check Ray's metrics "
            "port. For runpod/ray-cluster only."
        ),
    )
    ap.add_argument("--check-all-gpu", action="store_true")
    ap.add_argument(
        "--exclude-instance",
        action="append",
        default=[],
        metavar="PATTERN",
        help=(
            "fnmatch-style pattern of GPU display names to subtract from "
            "every produced group's candidate pool. Repeat for multiple "
            "patterns. Example: --exclude-instance '*Blackwell*' "
            "--exclude-instance 'RTX A4000'. Empty = no exclusions."
        ),
    )
    ap.add_argument(
        "--exclude-instance-for",
        action="append",
        default=[],
        type=_scoped_exclude_spec,
        dest="scoped_excludes",
        metavar="'REF_GLOB: PATTERN[, PATTERN...]'",
        help=(
            "Like --exclude-instance, but only for GPU refs matching "
            "REF_GLOB (fnmatch, case-sensitive, against the full ref). "
            "Matching refs get their own group so the block doesn't cost "
            "the other images that GPU. Repeat per rule; a ref matching "
            "several rules gets all their patterns. Example: "
            "--exclude-instance-for '*-torch260-*: B200*, B300*'"
        ),
    )
    ap.add_argument(
        "--min-cuda-version",
        default="",
        metavar="X.Y",
        help=(
            "Floor CUDA driver version that the pod's host must support "
            "(e.g. '13.0'). Emitted as `min_cuda_version` on every produced "
            "group. test_images.py uses it for images whose tag has no "
            "embedded CUDA marker (opaque upstream tags such as 25.11). "
            "Empty (default) = no floor."
        ),
    )
    ap.add_argument(
        "--cuda-version",
        action="append",
        default=[],
        dest="cuda_versions",
        metavar="X.Y|all",
        help=(
            "Turn on the GPU x CUDA axis: test each candidate GPU once per "
            "CUDA version instead of once overall. Repeat for several "
            "versions, or pass 'all' to use every version each GPU reports "
            "capacity for. Versions are pinned exactly via "
            "gpu.allowedCudaVersions, so this supersedes --min-cuda-version."
        ),
    )
    ap.add_argument(
        "--instance",
        action="append",
        default=[],
        dest="instances",
        metavar="DISPLAY_NAME",
        help=(
            "Test exactly this GPU display name (repeat for several). "
            "Emitted as `instances:`, which wins over catalog selection — so "
            "it cannot be combined with --check-all-gpu, and the budget / "
            "vRAM / vendor filters no longer apply."
        ),
    )
    ap.add_argument(
        "--cluster-nodes",
        type=int,
        default=2,
        help="Pods per Instant Cluster for --profile cluster (default: 2)",
    )
    ap.add_argument(
        "--cluster-gpus-per-node",
        type=int,
        default=0,
        help=(
            "GPUs per cluster node for --profile cluster. 0 (default) picks "
            "the smallest node size the GPU type offers."
        ),
    )
    ap.add_argument(
        "--cluster-types",
        type=lambda raw: [t.strip().upper() for t in raw.split(",") if t.strip()],
        default=None,
        help=(
            "createCluster types to try in order for --profile cluster, csv "
            "(e.g. SLURM,TRAINING). Empty keeps tests/runpod_smoke's default."
        ),
    )
    ap.add_argument("--output", required=True, type=Path)
    args = ap.parse_args()

    try:
        refs = json.loads(args.refs)
    except json.JSONDecodeError as exc:
        print(f"--refs is not valid JSON: {exc}", file=sys.stderr)
        return 1

    if not isinstance(refs, list) or not refs:
        print("--refs must be a non-empty JSON array", file=sys.stderr)
        return 1

    if args.instances and args.check_all_gpu:
        print(
            "--instance and --check-all-gpu are mutually exclusive: an "
            "explicit instance list wins over catalog selection",
            file=sys.stderr,
        )
        return 1

    for ref_glob, _ in args.scoped_excludes:
        if not any(fnmatch.fnmatchcase(r, ref_glob) for r in refs):
            print(f"note: --exclude-instance-for {ref_glob!r} matched no ref")

    groups = build_groups(
        args.profile,
        refs,
        budget=1.0 if args.budget is None else args.budget,
        explicit_budget=args.budget is not None,
        min_vram_gb=args.min_vram_gb,
        manufacturer=args.manufacturer,
        test_jupyter=args.test_jupyter,
        test_torch_packages=args.test_torch_packages,
        test_ports=args.test_port,
        test_comfyui=args.test_comfyui,
        test_comfyui_functional=args.test_comfyui_functional,
        test_comfyui_manager=args.test_comfyui_manager,
        test_vllm=args.test_vllm,
        test_pip_check=args.test_pip_check,
        pip_check_allow=args.pip_check_allow,
        test_ca_certs=args.test_ca_certs,
        min_ca_certs_version=args.min_ca_certs_version,
        test_python_tls=args.test_python_tls,
        python_tls_venv=args.python_tls_venv,
        revoked_ca_names=args.revoked_ca_name,
        test_uv=args.test_uv,
        test_virtualenv=args.test_virtualenv,
        test_python_path=args.test_python_path,
        test_autoresearch=args.test_autoresearch,
        test_burn=args.test_burn,
        test_blender=args.test_blender,
        test_dcgm_exporter=args.test_dcgm_exporter,
        test_ray=args.test_ray,
        check_all_gpu=args.check_all_gpu,
        instances=args.instances,
        exclude_instances=args.exclude_instance,
        scoped_excludes=args.scoped_excludes,
        min_cuda_version=(args.min_cuda_version or None),
        cuda_versions=args.cuda_versions,
        cluster_nodes=args.cluster_nodes,
        cluster_gpus_per_node=args.cluster_gpus_per_node,
        cluster_types=args.cluster_types,
    )

    if not groups:
        print(
            f"No groups produced from {len(refs)} refs with profile "
            f"{args.profile!r}",
            file=sys.stderr,
        )
        return 1

    args.output.parent.mkdir(parents=True, exist_ok=True)
    body = render_yaml(groups)
    args.output.write_text(body)
    print(f"Wrote {args.output}:")
    print(body)
    return 0


if __name__ == "__main__":
    sys.exit(main())
