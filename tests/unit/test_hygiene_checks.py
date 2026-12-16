"""Unit tests for the opt-in image hygiene checks.

The commands themselves only run inside a pod, so what is testable here is
everything around them: that a group gets exactly the checks it opted into,
that manifest-supplied names reach the command without breaking out of their
quoting, and that the pip-check allow-list gates pass/fail the way the
manifest promises.
"""

import base64
import io
import os
import shutil
import subprocess
import tarfile
import tempfile
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from runpod_smoke import checks, config  # noqa: E402
from runpod_smoke import runner  # noqa: E402
from runpod_smoke.runner import _hygiene_checks  # noqa: E402


def _reset_groups() -> None:
    for d in (
        config.GROUP_TEST_PIP_CHECK,
        config.GROUP_PIP_CHECK_ALLOW,
        config.GROUP_TEST_CA_CERTS,
        config.GROUP_TEST_PYTHON_TLS,
        config.GROUP_REVOKED_CA_NAMES,
        config.GROUP_PYTHON_TLS_VENV,
        config.GROUP_TEST_UV,
        config.GROUP_TEST_VIRTUALENV,
        config.GROUP_TEST_DCGM_EXPORTER,
        config.GROUP_TEST_PYTHON_PATH,
    ):
        d.clear()


def _run_pip_program(allowed, pip_output: str, pip_rc: int):
    """Execute the embedded pip-check program with `pip check` stubbed out.

    Returns (exit_code, printed_lines). exit_code is 0 when the program ran
    to completion without calling sys.exit.
    """
    command = checks.pip_check_command(allowed)
    program = command.split("<<'PY'\n", 1)[1].rsplit("PY", 1)[0]

    fake = types.ModuleType("subprocess")
    fake.run = lambda *a, **k: types.SimpleNamespace(
        stdout=pip_output, stderr="", returncode=pip_rc,
    )
    printed: list[str] = []
    saved = sys.modules.get("subprocess")
    sys.modules["subprocess"] = fake
    try:
        exec(program, {"print": printed.append, "__name__": "__main__"})
        code = 0
    except SystemExit as exc:
        code = exc.code or 0
    finally:
        if saved is not None:
            sys.modules["subprocess"] = saved
    return code, printed


class HygieneSelectionTests(unittest.TestCase):
    """Only the opted-in checks run, and always in the same order."""

    def setUp(self):
        _reset_groups()
        self.addCleanup(_reset_groups)

    def test_no_flags_means_no_checks(self):
        self.assertEqual(_hygiene_checks("grp"), [])

    def test_dcgm_exporter_is_opt_in(self):
        config.GROUP_TEST_DCGM_EXPORTER["grp"] = True
        labels = [label for label, _, _ in _hygiene_checks("grp")]
        self.assertEqual(labels, ["dcgm-exporter"])

    def test_only_opted_in_checks_appear(self):
        config.GROUP_TEST_UV["grp"] = True
        labels = [label for label, _, _ in _hygiene_checks("grp")]
        self.assertEqual(labels, ["uv"])

    def test_order_is_cheap_checks_first(self):
        for d in (
            config.GROUP_TEST_PIP_CHECK,
            config.GROUP_TEST_CA_CERTS,
            config.GROUP_TEST_PYTHON_TLS,
            config.GROUP_TEST_UV,
            config.GROUP_TEST_VIRTUALENV,
            config.GROUP_TEST_PYTHON_PATH,
        ):
            d["grp"] = True
        labels = [label for label, _, _ in _hygiene_checks("grp")]
        self.assertEqual(
            labels,
            [
                "pip check",
                "virtualenv",
                "python path",
                "uv",
                "CA trust store",
                "certifi / python TLS",
            ],
        )

    def test_flags_are_per_group(self):
        config.GROUP_TEST_CA_CERTS["one"] = True
        self.assertEqual([lbl for lbl, _ in _hygiene_checks("two")], [])


class RevokedCaNameTests(unittest.TestCase):
    """Manifest-supplied CA names reach both stores, and stay inert."""

    def setUp(self):
        _reset_groups()
        self.addCleanup(_reset_groups)

    def test_default_list_is_used_when_group_sets_none(self):
        config.GROUP_TEST_CA_CERTS["grp"] = True
        (_, command, _), = _hygiene_checks("grp")
        for name in checks.REVOKED_CA_NAMES:
            self.assertIn(name, command)

    def test_group_override_replaces_the_default(self):
        config.GROUP_TEST_CA_CERTS["grp"] = True
        config.GROUP_REVOKED_CA_NAMES["grp"] = ["SomeOtherRoot"]
        (_, command, _), = _hygiene_checks("grp")
        self.assertIn("SomeOtherRoot", command)
        self.assertNotIn("emSign", command)

    def test_override_reaches_the_certifi_check_too(self):
        config.GROUP_TEST_PYTHON_TLS["grp"] = True
        config.GROUP_REVOKED_CA_NAMES["grp"] = ["SomeOtherRoot"]
        (_, command, _), = _hygiene_checks("grp")
        self.assertIn("SomeOtherRoot", command)

    def test_shell_metacharacters_in_a_name_stay_literal(self):
        # The names come from a manifest, which CI generates from a workflow
        # input. A name must reach grep as one word, never run as a command.
        marker = Path(tempfile.gettempdir()) / "hygiene-quoting-probe"
        marker.unlink(missing_ok=True)
        names = [f"x'; touch {marker}; '", "plain Root"]
        loop = (
            f"for n in {checks._sh_quote_list(names)}; "
            "do printf '%s\\n' \"$n\"; done"
        )
        proc = subprocess.run(
            ["bash", "-c", loop], capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), names)
        self.assertFalse(marker.exists(), "quoted name was executed")

    def test_names_identify_one_root_not_a_family(self):
        # Distrust is per root: Ubuntu ships emSign ECC Root CA - G3
        # disabled while still trusting C1, C3 and G1. A family prefix
        # would fail on three roots nobody revoked.
        for name in checks.REVOKED_CA_NAMES:
            with self.subTest(name=name):
                self.assertGreater(
                    len(name.split()), 1,
                    f"{name!r} names a family, not a root",
                )

    def test_matching_normalises_underscores_to_spaces(self):
        # One spelling has to match both haystacks: openssl prints
        # 'CN=emSign Root CA - G1', the filename fallback has
        # 'emSign_Root_CA_-_G1.pem'.
        command = checks.ca_certs_check_command(("emSign Root CA - G1",))
        self.assertEqual(command.count("tr '_' ' '"), 2)

    def test_a_quoted_name_does_not_break_the_command(self):
        command = checks.ca_certs_check_command(["x'; touch /tmp/pwned; '"])
        proc = subprocess.run(
            ["bash", "-n"], input=command, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)


class CommandShapeTests(unittest.TestCase):
    """Each generated command is valid shell and says what it must."""

    def test_every_command_is_syntactically_valid_shell(self):
        commands = {
            "pip_check": checks.pip_check_command(("a b", "c'd")),
            "ca_certs": checks.ca_certs_check_command(("emSign",)),
            "python_tls": checks.python_tls_check_command(
                ("emSign",), "/opt/a b/activate",
            ),
            "uv": checks.uv_check_command(),
            "virtualenv": checks.virtualenv_check_command(),
            "python_path": checks.python_path_check_command(),
            "autoresearch": checks.autoresearch_check_command(),
            "burn": checks.burn_check_command(),
            "blender": checks.blender_check_command(),
            "dcgm_exporter": checks.dcgm_exporter_check_command(),
            "ray": checks.ray_check_command(),
        }
        for name, command in commands.items():
            with self.subTest(command=name):
                proc = subprocess.run(
                    ["bash", "-n"], input=command,
                    capture_output=True, text=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_python_tls_sources_the_venv_when_given(self):
        plain = checks.python_tls_check_command(("emSign",))
        self.assertFalse(plain.startswith(". "))
        venv = checks.python_tls_check_command(
            ("emSign",), "/opt/a b/activate",
        )
        self.assertTrue(venv.startswith(". '/opt/a b/activate'; "))

    def test_uv_check_rejects_a_second_copy_on_path(self):
        command = checks.uv_check_command()
        self.assertIn("expected one uv on PATH", command)
        self.assertIn("uv is also installed as a pip package", command)

    def test_python_path_check_enumerates_and_compares(self):
        command = checks.python_path_check_command()
        # Every python3.X in the image, not a fixed list, so a newly added
        # interpreter without the sitecustomize filter fails.
        self.assertIn("ls /usr/local/bin/python3.* /usr/bin/python3.*", command)
        self.assertIn("/usr/lib/python3/dist-packages", command)
        self.assertIn("still has /usr/lib/python3/dist-packages", command)
        self.assertIn("lost /usr/lib/python3/dist-packages", command)
        self.assertIn("python3 is $P3V but python is $PYV", command)

    def test_autoresearch_runs_train_in_the_venv(self):
        command = checks.autoresearch_check_command()
        self.assertIn("/opt/autoresearch/.venv/bin/activate", command)
        self.assertIn("runpy.run_path('train.py'", command)
        self.assertIn("prepare.TIME_BUDGET = 5", command)
        # Sequence length is shrunk so the check fits a cheap GPU.
        self.assertIn("prepare.MAX_SEQ_LEN = 256", command)

    def test_burn_runs_the_prebuilt_starter(self):
        command = checks.burn_check_command()
        self.assertIn("vulkaninfo --summary", command)
        # The binary itself, not `cargo run`, so the check never rebuilds.
        self.assertIn("/opt/burn-starter/target/release/burn-starter", command)
        self.assertNotIn("cargo", command)
        # Each thing the image adds is asserted from output, not exit codes.
        self.assertIn("deviceName.*nvidia", command)
        self.assertIn("'^cuda: OK'", command)
        self.assertIn("'^vulkan: OK'", command)
        self.assertIn("jupyter kernelspec list", command)
        # Anchored to the name column, so `rust-old` or a path does not match.
        self.assertIn("grep -qE '^[[:space:]]*rust[[:space:]]'", command)
        # Pinned to the image's EGL ICD, so the toolkit's GLX ICD cannot mask it.
        self.assertIn(
            "VK_ICD_FILENAMES=/usr/share/vulkan/icd.d/nvidia_egl_icd.json", command,
        )

    def test_blender_check_covers_what_the_image_adds(self):
        command = checks.blender_check_command(token="t0ken")
        self.assertIn("libnvoptix.so.1", command)
        # Missing graphics libraries show what the host mounted instead.
        self.assertIn("NVIDIA_DRIVER_CAPABILITIES", command)
        self.assertIn("blender -b --python-exit-code 1 --python /tmp/blender_smoke_render.py", command)
        # The device is asserted, never set, so the image's own choice is tested.
        self.assertIn('("OPTIX", "GPU")', command)
        self.assertNotIn("compute_device_type =", command)
        # EEVEE must draw on the GPU, not a software renderer.
        self.assertIn('"nvidia" not in renderer.lower()', command)
        # The MCP call uses the pod's token and a Host that is not localhost.
        self.assertIn("/tmp/blender_smoke_mcp.py t0ken", command)
        # A failed MCP step shows Blender's own logs, which exist only on the pod.
        self.assertIn("for f in /var/log/blender/*.log", command)
        # Poly Haven is on, code stays out of mcp.log, no Wayland error at start.
        self.assertIn('"source": "polyhaven"', command)
        self.assertIn("! grep -q 'Sending command' /var/log/blender/mcp.log", command)
        self.assertIn("! grep -q 'XDG_RUNTIME_DIR is invalid'", command)
        self.assertIn('HOST = "smoke-8000.proxy.runpod.net"', command)
        self.assertIn("expected 401", command)
        self.assertIn('"look"', command)
        self.assertIn("/tmp/blender_smoke_handler.py", command)
        # Both engines and an uploaded .blend go through the handler.
        self.assertIn('run("cycles"', command)
        self.assertIn('"engine": "BLENDER_EEVEE"', command)
        self.assertIn('run("blend_base64"', command)
        # The uploaded .blend is saved for video output, which once broke jobs,
        # and for EEVEE, which a job without an engine must keep.
        self.assertIn("im.media_type = 'VIDEO'", command)
        self.assertIn('1, "BLENDER_EEVEE", "GPU")', command)
        self.assertIn('"OPTIX")', command)
        # The worker is started the way a Serverless endpoint starts it.
        self.assertIn("BLENDER_MODE=serverless /opt/runpod/blender/start.sh --test_input", command)

    def test_blender_check_starts_from_an_empty_frame_dir(self):
        command = checks.blender_check_command(token="t0ken")
        out = checks.BLENDER_SMOKE_OUT
        self.assertIn(f"rm -rf {out} && mkdir -p {out}", command)
        for name in ("render-cycles.png", "render-eevee.png", "mcp-look.", "handler-{name}-{i}.png"):
            self.assertIn(f"{out}/{name}", command)
        # Frames are checked for the size asked for and against being blank.
        self.assertIn('size != job["resolution"]', command)
        self.assertIn("len(data) < MIN_FRAME_BYTES", command)

    def test_blender_check_defaults_to_the_pod_token(self):
        self.assertIn(
            checks.config.BLENDER_TEST_MCP_TOKEN, checks.blender_check_command(),
        )

    def test_dcgm_check_requires_the_dashboard_labels(self):
        command = checks.dcgm_exporter_check_command()
        self.assertIn("http://localhost:9400/metrics", command)
        # The dashboards' variables read these; both must carry the label.
        for series in checks.DCGM_DASHBOARD_SERIES:
            self.assertIn(series, command)
        # Lower-case and non-empty: 4.8.3 renamed `Hostname` -> `hostname`.
        self.assertIn('hostname=\\\"[^\\\"]', command)

    def test_dcgm_check_tolerates_mig_slices(self):
        # Embedded DCGM can't start on MIG; post_start.sh leaves it stopped
        # and the check must accept that instead of scraping :9400.
        command = checks.dcgm_exporter_check_command()
        self.assertIn("nvidia-smi -L", command)
        self.assertIn("*MIG-*", command)
        self.assertIn("*STOPPED*", command)
        mig_branch = command.index("if [ -n \"$MIG\" ]")
        self.assertLess(mig_branch, command.index("localhost:9400"))

    def test_dcgm_check_retries_within_the_ssh_timeout(self):
        from runpod_smoke.runner import _HYGIENE_TIMEOUT
        attempts, interval, curl_cap = 20, 5, 3
        command = checks.dcgm_exporter_check_command(attempts, interval)
        self.assertIn(f"seq 1 {attempts}", command)
        self.assertLess(attempts * (interval + curl_cap), _HYGIENE_TIMEOUT)
    def test_ray_check_uses_the_gpu_and_metrics_port(self):
        command = checks.ray_check_command()
        self.assertIn("ray start --head --metrics-export-port=20217", command)
        self.assertIn("ray.remote(num_gpus=1)", command)
        self.assertIn("device='cuda'", command)
        self.assertIn("127.0.0.1:20217/metrics", command)
        # Ray is stopped even when an assertion fails.
        self.assertIn("trap 'ray stop --force", command)

    def test_ca_check_proves_tls_still_works(self):
        # Over-pruning a trust store is as broken as not pruning it, so a
        # clean name scan alone must not be enough to pass.
        self.assertIn("https://pypi.org/simple/", checks.ca_certs_check_command())


class SetEFragmentTests(unittest.TestCase):
    """The fragments that `set -e` is easy to get wrong in.

    Every hygiene command runs under `set -e`, where a plain `cmd && echo`
    or a loop ending on a false test changes the exit status of the whole
    check. Both shapes shipped once and had to be fixed: the uv scan killed
    the check before it reported anything, and the TLS probe would have let
    a broken trust store pass.
    """

    def _bin(self, name: str, body: str) -> str:
        d = Path(tempfile.mkdtemp())
        script = d / name
        script.write_text(f"#!/bin/bash\n{body}\n")
        script.chmod(0o755)
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        return str(d)

    def _run(self, fragment: str, *dirs: str):
        # Fake binaries win, then the real PATH so tr/sed/wc resolve.
        path = ":".join([*dirs, "/usr/bin", "/bin"])
        return subprocess.run(
            ["/bin/bash", "-c", f"set -e; {fragment}; echo REACHED_END"],
            capture_output=True, text=True, env={"PATH": path},
        )

    def _empty_dir(self) -> str:
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        return d

    def test_uv_scan_survives_a_path_entry_without_uv(self):
        # The regression: a $PATH entry with no uv made the last loop
        # iteration exit 1, which killed the command substitution and —
        # under set -e — the whole check, before it reported anything.
        with_uv = self._bin("uv", "echo uv 0.0.0")
        proc = self._run(
            checks._UV_PATH_SCAN + '; printf "%s\\n" "$FOUND"',
            with_uv, self._empty_dir(),
        )
        self.assertIn("REACHED_END", proc.stdout, proc.stderr)
        self.assertIn(f"{with_uv}/uv", proc.stdout)

    def test_uv_scan_finds_every_copy(self):
        first = self._bin("uv", "true")
        second = self._bin("uv", "true")
        proc = self._run(
            checks._UV_PATH_SCAN + '; printf "%s\\n" "$FOUND"',
            first, second,
        )
        self.assertIn("REACHED_END", proc.stdout, proc.stderr)
        self.assertIn(f"{first}/uv", proc.stdout)
        self.assertIn(f"{second}/uv", proc.stdout)

    def test_uv_scan_dedupes_a_symlinked_path_entry(self):
        # usr-merge: /bin is a symlink to /usr/bin, so one uv is reachable
        # under two PATH entries. The scan must collapse them to a single copy.
        real = self._bin("uv", "true")
        parent = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, parent, ignore_errors=True)
        link = Path(parent) / "bin"
        link.symlink_to(real)
        proc = self._run(
            checks._UV_PATH_SCAN + '; printf "%s\\n" "$FOUND"',
            real, str(link),
        )
        self.assertIn("REACHED_END", proc.stdout, proc.stderr)
        hits = [ln for ln in proc.stdout.splitlines() if ln.endswith("/uv")]
        self.assertEqual(len(hits), 1, proc.stdout)

    def test_uv_scan_survives_when_no_entry_has_uv(self):
        proc = self._run(
            checks._UV_PATH_SCAN + '; printf "%s\\n" "$FOUND"',
            self._empty_dir(), self._empty_dir(),
        )
        self.assertIn("REACHED_END", proc.stdout, proc.stderr)

    def test_tls_probe_fails_the_check_when_the_fetch_fails(self):
        # A broken trust store must not reach a passing exit status.
        failing_curl = self._bin("curl", "exit 60")
        proc = self._run(checks._TLS_PROBE, failing_curl)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("REACHED_END", proc.stdout)

    def test_tls_probe_passes_when_the_fetch_succeeds(self):
        ok_curl = self._bin("curl", "exit 0")
        proc = self._run(checks._TLS_PROBE, ok_curl)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("REACHED_END", proc.stdout)


class CaCertsVersionFloorTests(unittest.TestCase):
    """The floor is the direct check: the distrust decision is the distro's,
    so what we assert is that its patched package actually arrived."""

    FLOOR = "20260816"
    # The patched builds the base Dockerfile pins, plus the pre-fix ones.
    PATCHED = ("20260816ubuntu0.24.04.1", "20260816ubuntu0.26.04.1")
    STALE = ("20240203", "20250419ubuntu0.24.04.1")

    def _compare(self, installed: str) -> int:
        """dpkg's own comparison, which is what the check shells out to."""
        return subprocess.run(
            ["dpkg", "--compare-versions", installed, "ge", self.FLOOR],
        ).returncode

    @unittest.skipIf(shutil.which("dpkg") is None, "dpkg not available")
    def test_patched_versions_clear_the_floor(self):
        for version in self.PATCHED:
            with self.subTest(version=version):
                self.assertEqual(self._compare(version), 0)

    @unittest.skipIf(shutil.which("dpkg") is None, "dpkg not available")
    def test_pre_fix_versions_do_not(self):
        for version in self.STALE:
            with self.subTest(version=version):
                self.assertNotEqual(self._compare(version), 0)

    def test_floor_is_only_emitted_when_asked_for(self):
        self.assertNotIn(
            "compare-versions", checks.ca_certs_check_command(("x",)),
        )
        self.assertIn(
            "compare-versions",
            checks.ca_certs_check_command(("x",), self.FLOOR),
        )

    def test_a_missing_package_fails_rather_than_passing_the_floor(self):
        # dpkg-query on an absent package yields an empty version, which
        # must not quietly compare as "good enough".
        command = checks.ca_certs_check_command(("x",), self.FLOOR)
        self.assertIn("ca-certificates is not installed via dpkg", command)

    def test_floor_is_quoted(self):
        command = checks.ca_certs_check_command(("x",), "2026; rm -rf /")
        proc = subprocess.run(
            ["bash", "-n"], input=command, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("'2026; rm -rf /'", command)


class PipCheckGatingTests(unittest.TestCase):
    """The allow-list decides pass/fail, and only for what it names."""

    CONFLICTS = (
        "datasets 4.4.1 has requirement fsspec<=2025.10.0, "
        "but you have fsspec 2026.6.0\n"
        "nvidia-resiliency-ext 0.4.1 requires pynvml, which is not installed."
    )

    def test_clean_pip_check_passes(self):
        code, printed = _run_pip_program((), "No broken requirements found.", 0)
        self.assertEqual(code, 0)
        self.assertTrue(any("pip check ok" in line for line in printed))

    def test_unlisted_conflict_fails(self):
        code, printed = _run_pip_program((), self.CONFLICTS, 1)
        self.assertEqual(code, 1)
        self.assertTrue(any("FAIL" in line for line in printed))

    def test_fully_allowed_conflicts_pass(self):
        code, _ = _run_pip_program(
            ("datasets 4.4.1", "nvidia-resiliency-ext"), self.CONFLICTS, 1,
        )
        self.assertEqual(code, 0)

    def test_a_new_conflict_still_fails_when_others_are_allowed(self):
        # The point of the allow-list: it must not become a blanket mute.
        code, printed = _run_pip_program(
            ("datasets 4.4.1",), self.CONFLICTS, 1,
        )
        self.assertEqual(code, 1)
        self.assertTrue(
            any("nvidia-resiliency-ext" in line for line in printed)
        )

    def test_allow_entries_are_matched_as_plain_substrings(self):
        # They are substrings, not patterns — a regex-looking entry must not
        # quietly match everything.
        code, _ = _run_pip_program((".*",), self.CONFLICTS, 1)
        self.assertEqual(code, 1)


class BlenderFrames(unittest.TestCase):
    """The frames the Blender check rendered come back as base64 between
    markers and are unpacked on the runner, never logged."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    @staticmethod
    def _tarball(files: dict) -> str:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return base64.b64encode(buf.getvalue()).decode()

    def test_collect_command_round_trip(self):
        out = self.tmp / "blender-smoke-out"
        out.mkdir()
        (out / "render-cycles.png").write_bytes(b"cycles")
        (out / "handler-eevee-0.png").write_bytes(b"eevee")
        with mock.patch.object(checks, "BLENDER_SMOKE_OUT", str(out)):
            command = checks.blender_collect_command()
        # COPYFILE_DISABLE: macOS tar would add ._* metadata files; the pod's GNU tar does not.
        proc = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=True,
                              env={**os.environ, "COPYFILE_DISABLE": "1"})
        saved = checks.save_blender_frames(f"ssh banner\n{proc.stdout}", str(self.tmp / "saved"))
        self.assertEqual(saved, ["handler-eevee-0.png", "render-cycles.png"])
        self.assertEqual((self.tmp / "saved/render-cycles.png").read_bytes(), b"cycles")

    def test_member_paths_cannot_leave_the_save_dir(self):
        payload = self._tarball({"blender-smoke-out/../../evil.png": b"x"})
        output = f"{checks._FRAMES_BEGIN}\n{payload}\n{checks._FRAMES_END}"
        saved = checks.save_blender_frames(output, str(self.tmp / "saved"))
        self.assertEqual(saved, ["evil.png"])
        self.assertTrue((self.tmp / "saved/evil.png").exists())
        self.assertFalse((self.tmp / "evil.png").exists())

    def test_no_frames_saves_nothing(self):
        for output in ("", "tar: blender-smoke-out: No such file",
                       f"{checks._FRAMES_BEGIN}\n\n{checks._FRAMES_END}"):
            self.assertEqual(checks.save_blender_frames(output, str(self.tmp / "s")), [])

    def test_runner_logs_names_not_base64(self):
        payload = self._tarball({"blender-smoke-out/look.png": b"png" * 1000})
        output = f"{checks._FRAMES_BEGIN}\n{payload}\n{checks._FRAMES_END}"
        lines = []
        with mock.patch.object(runner, "run_simple_check", return_value=(True, output)), \
                mock.patch.object(runner, "log", lambda msg, **_: lines.append(msg)), \
                mock.patch.object(config, "BLENDER_SAVE_DIR", str(self.tmp)):
            runner._save_blender_frames(None, "pod123")
        self.assertTrue((self.tmp / "pod123/look.png").exists())
        self.assertEqual(len(lines), 1)
        self.assertIn("look.png", lines[0])
        self.assertNotIn(payload[:40], lines[0])

    def test_a_broken_tarball_does_not_fail_the_check(self):
        output = f"{checks._FRAMES_BEGIN}\nbm90IGEgdGFyYmFsbA==\n{checks._FRAMES_END}"
        lines = []
        with mock.patch.object(runner, "run_simple_check", return_value=(True, output)), \
                mock.patch.object(runner, "log", lambda msg, **_: lines.append(msg)), \
                mock.patch.object(config, "BLENDER_SAVE_DIR", str(self.tmp)):
            runner._save_blender_frames(None, "pod123")
        self.assertIn("could not save the Blender frames", lines[0])


if __name__ == "__main__":
    unittest.main()
