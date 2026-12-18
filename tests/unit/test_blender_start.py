"""runpod/blender start.sh, run for real with its paths rewritten into a
temporary directory: every program it starts is a stub that records how it was
called.

Covers the mode switch (Pod vs Serverless), the token gate in front of the MCP
endpoint, the stale Xvfb lock, Xvfb's EGL vendor, the restart backoff and log
cap, and the hand-over to runpod/base's /start.sh.
"""

import os
import re
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
START = REPO_ROOT / "official-templates/blender/scripts/start.sh"

GOOD_TOKEN = "a-token-of-20-chars!"

# Records its name and arguments, then stays up like the real long-running
# program would, so start.sh's restart loop does not fire during a test.
STUB = """#!/bin/bash
echo "$(basename "$0") $*" >> "{calls}"
{extra}
exec sleep 30
"""


class StartScript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.calls = root / "calls.log"
        self.x11 = root / "x11"
        (self.x11 / ".X11-unix").mkdir(parents=True)
        home = root / "home"
        bin_dir = root / "bin"
        (home / "venv/bin").mkdir(parents=True)
        bin_dir.mkdir()

        egl = f'echo "$(basename "$0") egl=${{__EGL_VENDOR_LIBRARY_FILENAMES:-}}" >> "{self.calls}"'
        self.stub(bin_dir / "Xvfb", extra=(
            f'[ -e "{self.x11}/.X99-lock" ] && echo "Xvfb saw-lock" >> "{self.calls}"\n{egl}'
        ))
        self.stub(bin_dir / "blender", extra=egl)
        # The venv's python runs the MCP wrapper in the background (stays up)
        # or the handler in Serverless mode (exits, as the test expects).
        self.stub(home / "venv/bin/python", extra='case "$*" in *handler.py*) exit 0;; esac')
        self.stub(root / "base_start", extra="exit 0")
        self.bin_dir = bin_dir

        text = START.read_text()
        for name, value in {
            "BLENDER_HOME": home,
            "BLENDER_BIN": bin_dir / "blender",
            "BASE_START": root / "base_start",
            "LOG_DIR": root / "log",
            "X11_TMP": self.x11,
        }.items():
            pattern = re.compile(rf"^{name}=.*$", re.MULTILINE)
            self.assertEqual(len(pattern.findall(text)), 1, f"start.sh: no single {name}= line")
            text = pattern.sub(f"{name}={value}", text)
        self.script = root / "start.sh"
        self.script.write_text(text)

    def set_vars(self, **values):
        text = self.script.read_text()
        for name, value in values.items():
            pattern = re.compile(rf"^{name}=.*$", re.MULTILINE)
            self.assertEqual(len(pattern.findall(text)), 1, f"start.sh: no single {name}= line")
            text = pattern.sub(f"{name}={value}", text)
        self.script.write_text(text)

    def stub(self, path, extra=""):
        path.write_text(STUB.format(calls=self.calls, extra=extra))
        path.chmod(0o755)

    def run_start(self, env, *args, wait_for=None):
        """Run start.sh in its own session. Returns (exit code or None, output,
        recorded calls). With wait_for, waits until that call is recorded."""
        full_env = {
            "PATH": f"{self.bin_dir}:{os.environ['PATH']}",
            "HOME": self.tmp.name,
            **env,
        }
        proc = subprocess.Popen(
            ["bash", str(self.script), *args], env=full_env, start_new_session=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        try:
            if wait_for is None:
                out, _ = proc.communicate(timeout=20)
                return proc.returncode, out, self.read_calls()
            deadline = time.monotonic() + 20
            while not any(c.startswith(wait_for) for c in self.read_calls()):
                self.assertLess(time.monotonic(), deadline, f"{wait_for} never ran")
                time.sleep(0.1)
            # Background starts are issued before the exec; give them a moment.
            time.sleep(0.5)
            return None, "", self.read_calls()
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=10)
            proc.stdout.close()

    def read_calls(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def test_serverless_worker_runs_only_the_handler(self):
        code, _, calls = self.run_start({"RUNPOD_WEBHOOK_GET_JOB": "https://api/$ID"}, "--test_input", "{}")
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 1, calls)
        self.assertRegex(calls[0], r"^python -u .*/handler\.py --test_input \{\}$")

    def test_blender_mode_serverless_forces_the_handler(self):
        code, _, calls = self.run_start({"BLENDER_MODE": "serverless"})
        self.assertEqual(code, 0)
        self.assertEqual([c.split()[0:2] for c in calls], [["python", "-u"]])

    def test_unknown_mode_is_refused(self):
        code, out, calls = self.run_start({"BLENDER_MODE": "gui"})
        self.assertEqual(code, 1)
        self.assertIn("BLENDER_MODE must be pod or serverless, got 'gui'", out)
        self.assertEqual(calls, [])

    def test_pod_without_token_starts_blender_but_not_mcp(self):
        _, _, calls = self.run_start({}, "--flag", wait_for="base_start")
        self.assertIn("base_start --flag", calls)
        self.assertTrue(any(c.startswith("Xvfb :99 ") for c in calls), calls)
        self.assertIn(f"blender --python {Path(self.tmp.name) / 'home/runpod_blender_addon.py'}", calls)
        self.assertFalse(any("runpod_blender_mcp.py" in c for c in calls), calls)

    def test_only_xvfb_is_pinned_to_mesa_egl(self):
        _, _, calls = self.run_start({}, wait_for="blender egl=")
        self.assertIn("Xvfb egl=/usr/share/glvnd/egl_vendor.d/50_mesa.json", calls)
        self.assertIn("blender egl=", calls)

    def test_pod_with_short_token_does_not_start_mcp(self):
        _, _, calls = self.run_start({"BLENDER_MCP_TOKEN": "short-token"}, wait_for="base_start")
        self.assertFalse(any("runpod_blender_mcp.py" in c for c in calls), calls)

    def test_pod_with_token_starts_mcp(self):
        _, _, calls = self.run_start({"BLENDER_MCP_TOKEN": GOOD_TOKEN}, wait_for="base_start")
        self.assertTrue(any(c.endswith("/runpod_blender_mcp.py") for c in calls), calls)

    def test_messages_name_the_token_problem(self):
        for token, expected in (
            ("", "BLENDER_MCP_TOKEN is not set"),
            ("short-token", "shorter than 16 characters"),
            (GOOD_TOKEN, "Blender MCP endpoint: https://abc123-8000.proxy.runpod.net/mcp"),
        ):
            env = {"RUNPOD_POD_ID": "abc123"}
            if token:
                env["BLENDER_MCP_TOKEN"] = token
            proc = subprocess.Popen(
                ["bash", str(self.script)],
                env={"PATH": f"{self.bin_dir}:{os.environ['PATH']}", "HOME": self.tmp.name, **env},
                start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            try:
                # base_start is a stub that sleeps after recording; stop it.
                deadline = time.monotonic() + 20
                while not any(c.startswith("base_start") for c in self.read_calls()):
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.1)
            finally:
                os.killpg(proc.pid, signal.SIGKILL)
            out = proc.communicate(timeout=10)[0]
            self.assertIn(expected, out, token)
            self.calls.unlink()

    def test_blender_gets_a_private_runtime_dir_and_the_addon_script(self):
        self.stub(self.bin_dir / "blender", extra=f'echo "blender-xdg $XDG_RUNTIME_DIR" >> "{self.calls}"')
        _, _, calls = self.run_start({}, wait_for="blender-xdg")
        xdg = Path(next(c for c in calls if c.startswith("blender-xdg")).split(" ", 1)[1])
        self.assertEqual(xdg.parent, self.x11)
        self.assertEqual(xdg.stat().st_mode & 0o777, 0o700)
        self.assertIn(f"blender --python {Path(self.tmp.name) / 'home/runpod_blender_addon.py'}", calls)

    def test_stale_xvfb_lock_is_cleared_before_xvfb_starts(self):
        (self.x11 / ".X99-lock").write_text("12345\n")
        (self.x11 / ".X11-unix/X99").write_text("")
        _, _, calls = self.run_start({}, wait_for="Xvfb")
        self.assertNotIn("Xvfb saw-lock", calls)
        self.assertFalse((self.x11 / ".X99-lock").exists())
        self.assertFalse((self.x11 / ".X11-unix/X99").exists())

    def run_crash_loop(self, restarts):
        """Run start.sh with a Blender that exits at once, until it has been
        started `restarts` times. Returns the path of its log."""
        self.stub(self.bin_dir / "blender", extra='echo "blender output"; exit 1')
        proc = subprocess.Popen(
            ["bash", str(self.script)],
            env={"PATH": f"{self.bin_dir}:{os.environ['PATH']}", "HOME": self.tmp.name},
            start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 20
            while sum(c.startswith("blender") for c in self.read_calls()) < restarts:
                self.assertLess(time.monotonic(), deadline, f"blender not started {restarts} times")
                time.sleep(0.1)
            time.sleep(0.3)
        finally:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)
        return Path(self.tmp.name) / "log/blender.log"

    def test_a_crash_loop_backs_off_to_the_max_delay(self):
        self.set_vars(RESTART_MIN_DELAY=1, RESTART_MAX_DELAY=2)
        log = self.run_crash_loop(4)
        delays = re.findall(r"restarting in (\d+)s", log.read_text())
        self.assertEqual(delays[:3], ["1", "2", "2"])

    def test_an_oversized_log_is_moved_aside_before_a_restart(self):
        self.set_vars(LOG_MAX_BYTES=10)
        log = Path(self.tmp.name) / "log/blender.log"
        log.parent.mkdir()
        log.write_text("an old, oversized log\n")
        self.run_crash_loop(1)
        self.assertIn("an old, oversized log", log.with_suffix(".log.1").read_text())
        self.assertIn("blender output", log.read_text())
        self.assertNotIn("an old, oversized log", log.read_text())

if __name__ == "__main__":
    unittest.main()
