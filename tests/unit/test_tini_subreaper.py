"""Every Pod image that runs tini has to register it as a child subreaper.

A Runpod Pod does not start the image's entrypoint as PID 1, so without `-s`
tini reaps nothing and prints a three-line warning into every Pod log. Nothing
in the build-time checks sees that, which is why it is asserted here.

The sandbox images are out of scope: they do not run as Pods, and openclaw
keeps the upstream entrypoint.
"""

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = REPO_ROOT / "official-templates"

POD_IMAGES = [
    "autoresearch",
    "base",
    "blender",
    "burn",
    "comfyui",
    "filebrowser",
    "k3s-node",
    "vllm",
]

ENTRYPOINT = re.compile(r"^ENTRYPOINT\s+(\[.*\])\s*$", re.MULTILINE)


class TiniSubreaper(unittest.TestCase):
    def test_pod_dockerfiles_run_tini_with_s(self):
        seen = 0
        for name in POD_IMAGES:
            dockerfile = TEMPLATES / name / "Dockerfile"
            self.assertTrue(dockerfile.is_file(), f"{dockerfile} is missing")
            for line in ENTRYPOINT.findall(dockerfile.read_text()):
                if "tini" not in line:
                    continue
                seen += 1
                self.assertIn(
                    '"-s"', line,
                    f"{name}: tini needs -s, a Pod does not run it as PID 1",
                )
        self.assertEqual(seen, len(POD_IMAGES), "every Pod image runs tini")

    def test_ray_cluster_launcher_runs_tini_with_s(self):
        """ray-cluster invokes tini from its launcher, not from the ENTRYPOINT."""
        launcher = TEMPLATES / "ray-cluster/ray/entrypoint.sh"
        self.assertIn("tini=(/usr/bin/tini -s -g --)", launcher.read_text())

    def test_slurm_cluster_launcher_runs_tini_with_s(self):
        launcher = TEMPLATES / "slurm-cluster/slurm/entrypoint.sh"
        self.assertIn("/usr/bin/tini -s -g --", launcher.read_text())


if __name__ == "__main__":
    unittest.main()
