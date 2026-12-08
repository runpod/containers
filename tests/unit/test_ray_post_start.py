"""The ray-cluster post-start hook's Prometheus scrape job.

post_start.sh runs whole against a scratch prometheus.yml. The Grafana "Ray
nodes" panel counts `up{job="ray", ray_endpoint="node"}`, so the relabel the
hook appends must label exactly the targets on RAY_METRICS_PORT; if it
drifts, the panel reads 0 and nothing fails.
"""

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

RAY = Path(__file__).resolve().parents[2] / "official-templates/ray-cluster"
SCRIPT = RAY / "post_start.sh"
DASHBOARD = RAY / "config/dashboards/06-ray-cluster.json"
BASE_CONFIG = "scrape_configs:\n  - job_name: prometheus\n"


def run_hook(env, config=BASE_CONFIG, runs=1):
    """Run the hook `runs` times; return the resulting prometheus.yml."""
    with tempfile.TemporaryDirectory() as tmp:
        prom = Path(tmp) / "prometheus.yml"
        prom.write_text(config)
        script = Path(tmp) / "post_start.sh"
        script.write_text(
            SCRIPT.read_text().replace("/etc/prometheus/prometheus.yml", str(prom))
        )
        for _ in range(runs):
            subprocess.run(
                ["bash", str(script)],
                env={"PATH": "/usr/bin:/bin", **env},
                check=True,
                capture_output=True,
            )
        return prom.read_text()


def node_regex(config):
    match = re.search(r"regex: '(.+)'", config)
    return match.group(1) if match else None


class RayScrapeJob(unittest.TestCase):
    def test_relabel_marks_only_the_node_metrics_port(self):
        # Prometheus anchors the regex, so fullmatch is what it does.
        # <description>, <RAY_METRICS_PORT>, <target>, <labelled node?>
        rows = [
            ("default port, a node", "20217", "10.0.0.5:20217", True),
            ("overridden port, a node", "20227", "10.0.0.5:20227", True),
            ("overridden port, the old default", "20227", "10.0.0.5:20217", False),
            ("head autoscaler metrics", "20217", "10.0.0.5:44217", False),
            ("head dashboard metrics", "20217", "10.0.0.5:44227", False),
            ("port is only a prefix", "20217", "10.0.0.5:202170", False),
            ("port is only a suffix", "20217", "10.0.0.5:120217", False),
        ]
        for what, port, target, want in rows:
            with self.subTest(what):
                config = run_hook({"NODE_RANK": "0", "RAY_METRICS_PORT": port})
                regex = node_regex(config)
                self.assertIsNotNone(regex, config)
                self.assertEqual(bool(re.fullmatch(regex, target)), want)

    def test_job_labels_agree_with_the_dashboard_panel(self):
        config = run_hook({"NODE_RANK": "0", "RAY_METRICS_PORT": "20217"})
        self.assertIn("target_label: ray_endpoint", config)
        self.assertIn("replacement: node", config)
        self.assertIn("job_name: ray", config)
        self.assertIn('up{job=\\"ray\\", ray_endpoint=\\"node\\"}', DASHBOARD.read_text())
        json.loads(DASHBOARD.read_text())

    def test_job_is_added_once(self):
        config = run_hook({"NODE_RANK": "0", "RAY_METRICS_PORT": "20217"}, runs=2)
        self.assertEqual(config.count("job_name: ray"), 1)

    def test_workers_and_opt_out_add_no_job(self):
        rows = [
            ("worker", {"NODE_RANK": "1", "RAY_METRICS_PORT": "20217"}),
            ("metrics off", {"NODE_RANK": "0", "RAY_CLUSTER_METRICS": "0"}),
        ]
        for what, env in rows:
            with self.subTest(what):
                self.assertEqual(run_hook(env), BASE_CONFIG)


if __name__ == "__main__":
    unittest.main()
