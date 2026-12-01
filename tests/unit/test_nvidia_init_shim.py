"""container-template/nvidia-init.sh, the shim base runs under tini.

Docker replaces an inherited ENTRYPOINT rather than adding to it, so base's own
`ENTRYPOINT ["/usr/bin/tini", "-s", "-g", "--", "/opt/runpod/nvidia-init"]` drops
the entrypoint the CUDA and NGC parents ship. The shim puts it back when the
parent has one and gets out of the way when it does not, which is the case for
the plain Ubuntu and ROCm parents of the same Dockerfile.

Each test runs the real script with the NVIDIA path rewritten into a temporary
directory, so a parent entrypoint can be present or absent.
"""

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SHIM = REPO_ROOT / "container-template/nvidia-init.sh"
NVIDIA_ENTRYPOINT = "/opt/nvidia/nvidia_entrypoint.sh"


class NvidiaInitShim(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.fake_entrypoint = root / "nvidia_entrypoint.sh"
        text = SHIM.read_text()
        self.assertIn(
            NVIDIA_ENTRYPOINT, text,
            f"{SHIM}: no longer refers to {NVIDIA_ENTRYPOINT}. If the parent "
            "entrypoint moved, update this test; the chain still has to hold.",
        )
        self.shim = root / "nvidia-init"
        self.shim.write_text(text.replace(NVIDIA_ENTRYPOINT, str(self.fake_entrypoint)))
        self.shim.chmod(self.shim.stat().st_mode | stat.S_IXUSR)

    def write_parent_entrypoint(self):
        self.fake_entrypoint.write_text(
            '#!/bin/sh\necho "nvidia-entrypoint-ran"\nexec "$@"\n'
        )
        self.fake_entrypoint.chmod(self.fake_entrypoint.stat().st_mode | stat.S_IXUSR)

    def run_shim(self, *args):
        return subprocess.run(
            [str(self.shim), *args], capture_output=True, text=True, timeout=30,
        )

    def test_runs_the_command_when_the_parent_has_no_entrypoint(self):
        """Ubuntu and ROCm parents: the shim must not swallow the CMD."""
        r = self.run_shim("sh", "-c", 'echo "cmd-ran args=$*"', "_", "a", "b")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("cmd-ran args=a b", r.stdout)
        self.assertNotIn("nvidia-entrypoint-ran", r.stdout)

    def test_runs_the_parent_entrypoint_first_then_the_command(self):
        """CUDA and NGC parents: their diagnostics stay in the pod log."""
        self.write_parent_entrypoint()
        r = self.run_shim("sh", "-c", 'echo "cmd-ran args=$*"', "_", "a", "b")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(
            r.stdout.index("nvidia-entrypoint-ran"), r.stdout.index("cmd-ran"),
            "the parent entrypoint has to run before the command",
        )
        self.assertIn("cmd-ran args=a b", r.stdout)

    def test_a_non_executable_parent_entrypoint_is_skipped(self):
        """A parent file we cannot run must not take the CMD down with it."""
        self.fake_entrypoint.write_text("#!/bin/sh\nexit 0\n")
        self.fake_entrypoint.chmod(0o644)
        r = self.run_shim("sh", "-c", "echo cmd-ran")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("cmd-ran", r.stdout)

    def test_the_command_exit_code_is_propagated(self):
        """Runpod restarts a pod on a non-zero exit, so it has to survive."""
        for parent in (False, True):
            with self.subTest(parent_entrypoint=parent):
                if parent:
                    self.write_parent_entrypoint()
                self.assertEqual(self.run_shim("sh", "-c", "exit 42").returncode, 42)

    def test_nothing_is_left_between_tini_and_the_command(self):
        """The shim execs, so the CMD keeps the PID tini started it with."""
        r = self.run_shim("sh", "-c", 'echo "ppid-comm=$(ps -o comm= -p $PPID)"')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("nvidia-init", r.stdout)

    def test_base_dockerfile_wires_the_shim_into_the_entrypoint(self):
        dockerfile = (REPO_ROOT / "official-templates/base/Dockerfile").read_text()
        self.assertIn(
            'ENTRYPOINT ["/usr/bin/tini", "-s", "-g", "--", "/opt/runpod/nvidia-init"]',
            dockerfile,
            "base must run the shim under tini, or the parent entrypoint is lost",
        )
        self.assertIn(
            "nvidia-init.sh /opt/runpod/nvidia-init", dockerfile,
            "base must copy the shim in, or the ENTRYPOINT cannot execute",
        )


if __name__ == "__main__":
    unittest.main()
