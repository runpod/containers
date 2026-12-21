"""The cluster Prometheus TSDB can be moved onto durable storage.

pytorch-cluster owns the setting and ray-cluster inherits it. Ray edits the
inherited supervisor command at build time to add retention limits, so its
patch must not accidentally restore a hardcoded storage path.
"""

import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PYTORCH = REPO_ROOT / "official-templates/pytorch-cluster"
RAY = REPO_ROOT / "official-templates/ray-cluster"
STORAGE_ARGUMENT = '--storage.tsdb.path="%(ENV_PROMETHEUS_STORAGE_PATH)s"'


class PrometheusStoragePath(unittest.TestCase):
    def setUp(self):
        self.dockerfile = (PYTORCH / "Dockerfile").read_text()
        self.post_start = (PYTORCH / "post_start.sh").read_text()
        self.supervisor = (PYTORCH / "config/supervisor/cluster.conf").read_text()
        self.ray_dockerfile = (RAY / "Dockerfile").read_text()

    def test_default_preserves_the_existing_container_local_path(self):
        self.assertIn(
            "ENV PROMETHEUS_STORAGE_PATH=/var/lib/prometheus", self.dockerfile,
            "Supervisor requires the variable to exist; the Dockerfile must "
            "supply the backward-compatible default",
        )

    def test_post_start_defaults_unset_or_empty_storage_path(self):
        default = (
            'export PROMETHEUS_STORAGE_PATH='
            '"${PROMETHEUS_STORAGE_PATH:-/var/lib/prometheus}"'
        )
        self.assertIn(default, self.post_start)
        self.assertLess(
            self.post_start.index(default), self.post_start.index("supervisord -c"),
            "The fallback must run before supervisord parses cluster.conf",
        )

    def test_supervisor_expands_the_runtime_storage_path(self):
        command = next(
            line for line in self.supervisor.splitlines()
            if line.startswith("command=/usr/local/bin/prometheus ")
        )
        self.assertIn(STORAGE_ARGUMENT, command)
        self.assertNotIn("--storage.tsdb.path=/var/lib/prometheus", command)

    def test_ray_retention_patch_keeps_the_configurable_path(self):
        retention = (
            "--storage.tsdb.retention.time=7d --storage.tsdb.retention.size=10GB"
        )
        listen = "--web.listen-address=127.0.0.1:9090"
        self.assertIn(
            f"s|{listen}|& {retention}|", self.ray_dockerfile,
            "Keep this test in sync with Ray's supervisor-command patch",
        )

        # Apply the same substitution as Ray's Dockerfile and verify the result.
        ray_supervisor = self.supervisor.replace(listen, f"{listen} {retention}", 1)
        self.assertIn(STORAGE_ARGUMENT, ray_supervisor)
        self.assertIn(retention, ray_supervisor)

    def test_both_image_readmes_document_the_setting(self):
        for template in (PYTORCH, RAY):
            with self.subTest(template=template.name):
                readme = (template / "README.md").read_text()
                self.assertIn("PROMETHEUS_STORAGE_PATH", readme)
                self.assertIn("/workspace/prometheus", readme)


if __name__ == "__main__":
    unittest.main()
