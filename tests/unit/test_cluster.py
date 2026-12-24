"""Instant Cluster smoke path: dev targeting, cluster API plumbing, the
pytorch-cluster checks and the orchestration's teardown guarantees.

No network: the API, SSH and proxy are mocked. The shell snippets are only
syntax-checked with `bash -n`, except the Prometheus target counter, which
runs against a local fake of /api/v1/targets.
"""

import http.server
import importlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from runpod_smoke import (
    api, checks, cluster, cluster_checks, cluster_report, cluster_runner, config,
)


class EnvTargeting(unittest.TestCase):
    def tearDown(self):
        importlib.reload(config)

    def _reload(self, **env):
        with mock.patch.dict(os.environ, env, clear=False):
            for key in ("RUNPOD_ENV", "RUNPOD_API_ORIGIN", "RUNPOD_PROXY_DOMAIN"):
                if key not in env:
                    os.environ.pop(key, None)
            importlib.reload(config)

    def test_prod_is_the_default(self):
        self._reload()
        self.assertEqual(config.REST_URL, "https://api.runpod.io/v2")
        self.assertEqual(
            config.proxy_url("abc", 8888), "https://abc-8888.proxy.runpod.net",
        )

    def test_dev_switches_api_graphql_and_proxy(self):
        self._reload(RUNPOD_ENV="dev")
        self.assertEqual(config.REST_URL, "https://api.runpod.dev/v2")
        self.assertEqual(config.GRAPHQL_URL, "https://api.runpod.dev/graphql")
        self.assertEqual(
            config.proxy_url("abc", 8889), "https://abc-8889.dev-proxy.runpod.net"
        )

    def test_explicit_hosts_override_the_env_defaults(self):
        self._reload(
            RUNPOD_ENV="dev", RUNPOD_API_ORIGIN="https://api.example/",
            RUNPOD_PROXY_DOMAIN="px.example",
        )
        self.assertEqual(config.REST_URL, "https://api.example/v2")
        self.assertEqual(config.proxy_url("p", 1), "https://p-1.px.example")


class GraphqlErrors(unittest.TestCase):
    def test_errors_in_a_200_are_not_success(self):
        msg = "There are no longer any instances available"
        payload = {"errors": [{"message": msg}]}
        with mock.patch.object(api, "_send", return_value=(200, payload)):
            status, data = api.graphql("q")
        self.assertEqual(status, 400)
        self.assertEqual(api.classify_error(status, data), "UNAVAILABLE")

    def test_insufficient_resources_is_capacity(self):
        """createCluster's reply when no hosts can fit the cluster (dev)."""
        payload = {"errors": [{"message": "Insufficient resources"}]}
        with mock.patch.object(api, "_send", return_value=(200, payload)):
            status, data = api.graphql("q")
        self.assertEqual(api.classify_error(status, data), "UNAVAILABLE")

    def test_account_gpu_quota_is_capacity(self):
        detail = (
            "This account's plan allows 48 concurrent GPUs across Pods and "
            "Serverless; 37 are in use. Upgrade the plan or free capacity to "
            "deploy more."
        )
        self.assertEqual(api.classify_error(400, {"detail": detail}), "UNAVAILABLE")

    def test_server_error_stays_transient(self):
        payload = {"errors": [{"message": "boom"}]}
        with mock.patch.object(api, "_send", return_value=(502, payload)):
            status, data = api.graphql("q")
        self.assertEqual(api.classify_error(status, data), "TRANSIENT")

    def test_success_unwraps_data(self):
        with mock.patch.object(api, "_send", return_value=(200, {"data": {"x": 1}})):
            self.assertEqual(api.graphql("q"), (200, {"x": 1}))


class ClusterApi(unittest.TestCase):
    def setUp(self):
        cluster._last_delete_at = None

    def test_nodes_sorted_by_rank_and_unplaced_pods_skipped(self):
        nodes = cluster.parse_cluster_nodes([
            {"id": "b", "clusterIdx": 1, "clusterIp": "10.65.0.3"},
            {"id": "c", "clusterIdx": None},
            {"id": "a", "clusterIdx": 0, "clusterIp": "10.65.0.2"},
            {"clusterIdx": 2},
        ])
        self.assertEqual([n.pod_id for n in nodes], ["a", "b"])
        self.assertTrue(nodes[0].is_head)
        self.assertEqual(nodes[1].hostname, "node-1")

    def test_catalog_keeps_cluster_types_cheapest_node_first(self):
        catalog = cluster.parse_cluster_catalog([
            {"id": "NVIDIA A40", "nodeGroupGpuSizes": [10], "clusterPrice": 0.42},
            {"id": "NVIDIA GeForce RTX 4090", "nodeGroupGpuSizes": [2],
             "clusterPrice": 0.888},
            {"id": "NVIDIA L4", "nodeGroupGpuSizes": [1], "clusterPrice": 0.6},
            {"id": "unknown", "nodeGroupGpuSizes": [1], "clusterPrice": 0.1},
            {"id": "NVIDIA H100", "nodeGroupGpuSizes": [], "clusterPrice": 2},
        ])
        self.assertEqual(
            [g.gpu_id for g in catalog],
            ["NVIDIA L4", "NVIDIA GeForce RTX 4090", "NVIDIA A40"],
        )

    def test_gpus_per_node(self):
        self.assertEqual(cluster.pick_gpus_per_node(0, [2, 8]), 2)
        self.assertEqual(cluster.pick_gpus_per_node(8, [2, 8]), 8)
        self.assertIsNone(cluster.pick_gpus_per_node(4, [2, 8]))
        self.assertIsNone(cluster.pick_gpus_per_node(0, []))

    def test_create_input_exposes_grafana_and_points_it_at_the_proxy(self):
        body = cluster.create_cluster_input(
            "runpod/pytorch-cluster:1.4.0-cu1281-torch280-ubuntu2404",
            "NVIDIA L4", "smoketest-1-0001-1", node_count=2, gpus_per_node=1,
        )
        self.assertIn(f"{config.GRAFANA_PORT}/http", body["ports"])
        self.assertIn("8888/http", body["ports"])
        self.assertIn("22/tcp", body["ports"])
        env = {e["key"]: e["value"] for e in body["env"]}
        self.assertEqual(env["RUNPOD_PROXY_BASE"], config.PROXY_DOMAIN)
        self.assertEqual(env["JUPYTER_PASSWORD"], config.JUPYTER_TEST_PASSWORD)
        self.assertEqual(body["minCudaVersion"], "12.8")
        self.assertEqual((body["podCount"], body["type"]), (2, "TRAINING"))
        self.assertTrue(body["startSsh"])

    def _price(self, live, static, gpus=2):
        data = {"gpuTypes": [{"clusterPrice": static,
                              "lowestPrice": {"uninterruptablePrice": live}}]}
        with mock.patch.object(api, "graphql", return_value=(200, data)):
            return cluster.node_price("NVIDIA GeForce RTX 4090", gpus)

    def test_node_price_uses_the_live_cluster_price(self):
        """createCluster's minimum check compares against exactly this."""
        self.assertEqual(self._price(1.48, 0.888), 1.48)

    def test_node_price_falls_back_to_static_price_per_node(self):
        """dev returns no live price for L4; 0.6 x 1 clears its 0.5 floor."""
        self.assertEqual(self._price(None, 0.6, gpus=1), 0.6)

    def test_node_price_override(self):
        with mock.patch.object(config, "CLUSTER_DEPLOY_COST", 9.5), \
             mock.patch.object(api, "graphql") as gql:
            self.assertEqual(cluster.node_price("x", 1), 9.5)
        gql.assert_not_called()

    def test_deploy_cost_is_the_whole_cluster_price(self):
        """The API divides deployCost by podCount before the minimum check."""
        created = (200, {"createCluster": {"id": "c"}})
        with mock.patch.object(cluster, "node_price", return_value=1.48), \
             mock.patch.object(api, "graphql", return_value=created) as gql:
            cid, _, _ = cluster.create_cluster(
                "img", "NVIDIA GeForce RTX 4090", "n", node_count=2, gpus_per_node=2,
            )
        self.assertEqual(cid, "c")
        self.assertEqual(gql.call_args.args[1]["input"]["deployCost"], 2.96)

    def test_create_capacity_error_is_unavailable(self):
        err = (400, {"detail": "There are no longer any instances available"})
        with mock.patch.object(api, "graphql", return_value=err):
            cid, kind, _ = cluster.create_cluster(
                "img", "NVIDIA L4", "n", node_count=2, gpus_per_node=1,
            )
        self.assertIsNone(cid)
        self.assertEqual(kind, "UNAVAILABLE")

    def test_delete_of_a_missing_cluster_is_success(self):
        missing = (400, {"detail": "Cluster not found"})
        with mock.patch.object(api, "graphql", return_value=missing):
            self.assertEqual(cluster.delete_cluster("x"), (True, ""))

    def test_cleanup_all_deletes_registered_clusters(self):
        cluster.register_cluster("c1")
        with mock.patch.object(cluster, "delete_cluster", return_value=(True, "")) as d:
            cluster.cleanup_all_clusters()
        d.assert_called_once_with("c1")
        self.assertNotIn("c1", cluster.ACTIVE_CLUSTER_IDS)


class RecreateCooldown(unittest.TestCase):
    """A cluster created right after another was deleted can get a cluster
    network where no node reaches node-N, so createCluster waits out
    CLUSTER_RECREATE_COOLDOWN after the run's last delete."""

    def setUp(self):
        cluster._last_delete_at = None

    def tearDown(self):
        cluster._last_delete_at = None

    @staticmethod
    def _elapse(seconds):
        # Sleeping moves the last delete back instead of the clock forward.
        if cluster._last_delete_at is not None:
            cluster._last_delete_at -= seconds

    def _create(self, on_sleep=None):
        created = (200, {"createCluster": {"id": "c"}})
        with mock.patch.object(cluster, "node_price", return_value=1.0), \
             mock.patch.object(api, "graphql", return_value=created), \
             mock.patch.object(cluster.time, "sleep",
                               side_effect=on_sleep or self._elapse) as sleep:
            cluster.create_cluster("img", "g", "n", node_count=2, gpus_per_node=1)
        return sleep

    def test_first_create_does_not_wait(self):
        self._create().assert_not_called()

    def test_create_right_after_a_delete_waits_out_the_cooldown(self):
        with mock.patch.object(cluster, "delete_cluster", return_value=(True, "")), \
             mock.patch.object(config, "CLUSTER_RECREATE_COOLDOWN", 300):
            cluster.cleanup_cluster("old")
            sleep = self._create()
        sleep.assert_called()
        self.assertGreater(sleep.call_args_list[0].args[0], 290)
        self.assertLessEqual(sleep.call_args_list[0].args[0], 300)

    def test_a_delete_during_the_wait_restarts_it(self):
        sleep_calls = []

        def other_worker_deletes(seconds):
            sleep_calls.append(seconds)
            if len(sleep_calls) == 1:
                cluster.cleanup_cluster("other")
            else:
                self._elapse(seconds)

        with mock.patch.object(cluster, "delete_cluster", return_value=(True, "")), \
             mock.patch.object(config, "CLUSTER_RECREATE_COOLDOWN", 300):
            cluster.cleanup_cluster("old")
            self._create(other_worker_deletes)
        self.assertEqual(len(sleep_calls), 2)
        self.assertGreater(sleep_calls[1], 290)

    def test_a_failed_delete_still_starts_the_cooldown(self):
        with mock.patch.object(cluster, "delete_cluster", return_value=(False, "x")), \
             mock.patch.object(config, "CLUSTER_RECREATE_COOLDOWN", 300):
            cluster.cleanup_cluster("old")
            self.assertGreater(cluster.recreate_cooldown_left(), 290)

    def test_elapsed_cooldown_does_not_wait(self):
        cluster._last_delete_at = cluster.time.monotonic() - 301
        with mock.patch.object(config, "CLUSTER_RECREATE_COOLDOWN", 300):
            self._create().assert_not_called()

    def test_zero_disables_the_cooldown(self):
        with mock.patch.object(cluster, "delete_cluster", return_value=(True, "")), \
             mock.patch.object(config, "CLUSTER_RECREATE_COOLDOWN", 0):
            cluster.cleanup_cluster("old")
            self._create().assert_not_called()


class ProdGuard(unittest.TestCase):
    def setUp(self):
        sys.argv = ["test_images.py"]
        import test_images
        self.ti = test_images
        self.addCleanup(config.GROUP_CLUSTER.clear)
        self.addCleanup(config.GROUP_CLUSTER_NODES.clear)
        self.addCleanup(config.GROUP_CLUSTER_GPUS_PER_NODE.clear)
        self.addCleanup(config.GROUP_TEST_JUPYTER.clear)

    def test_cluster_group_refuses_prod(self):
        with mock.patch.object(config, "RUNPOD_ENV", "prod"), \
             mock.patch.object(config, "ALLOW_PROD_CLUSTERS", False):
            with self.assertRaisesRegex(ValueError, "RUNPOD_ENV=dev"):
                self.ti._apply_cluster_flags("c", {"cluster": True})

    def test_cluster_group_on_dev_implies_jupyter(self):
        with mock.patch.object(config, "RUNPOD_ENV", "dev"):
            self.ti._apply_cluster_flags(
                "c", {"cluster": True, "cluster_nodes": 3, "cluster_gpus_per_node": 2},
            )
        self.assertTrue(config.GROUP_CLUSTER["c"])
        self.assertTrue(config.GROUP_TEST_JUPYTER["c"])
        self.assertEqual(config.GROUP_CLUSTER_NODES["c"], 3)
        self.assertEqual(config.GROUP_CLUSTER_GPUS_PER_NODE["c"], 2)

    def test_bad_node_count_is_rejected(self):
        with mock.patch.object(config, "RUNPOD_ENV", "dev"):
            with self.assertRaises(ValueError):
                self.ti._apply_cluster_flags("c", {"cluster": True, "cluster_nodes": 0})

    def test_cluster_jobs_are_planned_once_without_a_cuda_axis(self):
        config.GROUP_CLUSTER["c"] = True
        manifest = {"c": {"images": ["img"], "cuda_versions": "all"}}
        with mock.patch.object(config, "CLOUD_TYPES", ["SECURE", "COMMUNITY"]):
            first = self.ti._build_jobs(manifest, {"c": ["L4"]}, None, [], "SECURE")
            second = self.ti._build_jobs(manifest, {"c": ["L4"]}, None, [], "COMMUNITY")
        self.assertEqual(first, [("img", "c", ["L4"], "", "SECURE")])
        self.assertEqual(second, [])


@unittest.skipUnless(shutil.which("bash"), "bash not available")
class ShellSnippets(unittest.TestCase):
    def _bash_n(self, script):
        r = subprocess.run(["bash", "-n", "-c", script], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_snippets_parse(self):
        self._bash_n(cluster_checks.node_identity_command(0))
        self._bash_n(cluster_checks.head_monitoring_command(2, 30))
        self._bash_n(cluster_checks.head_monitoring_command(2, 30, require_dcgm=False))
        self._bash_n(cluster_checks.worker_monitoring_command(30))

    def test_identity_names_the_expected_host(self):
        self.assertIn("node-3", cluster_checks.node_identity_command(3))

    def test_head_waits_for_every_program_and_job(self):
        cmd = cluster_checks.head_monitoring_command(4, 30)
        for program in cluster_checks.HEAD_PROGRAMS:
            self.assertIn(program, cmd)
        self.assertTrue(cmd.rstrip().endswith("4 30 node dcgm"))
        no_dcgm = cluster_checks.head_monitoring_command(4, 30, require_dcgm=False)
        self.assertNotIn("dcgm-exporter", no_dcgm)
        self.assertTrue(no_dcgm.rstrip().endswith("4 30 node"))

    def test_worker_rejects_head_only_services(self):
        cmd = cluster_checks.worker_monitoring_command(30)
        for program in cluster_checks.HEAD_ONLY_PROGRAMS:
            self.assertIn(program, cmd)


class _Targets(http.server.BaseHTTPRequestHandler):
    payload: dict = {}

    def do_GET(self):  # noqa: N802
        body = json.dumps(self.payload).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class PrometheusTargetCounter(unittest.TestCase):
    """Runs the embedded program for real against a fake targets API."""

    def _run(self, targets, want, head_host=""):
        _Targets.payload = {"data": {"activeTargets": targets}}
        try:
            server = http.server.HTTPServer(("127.0.0.1", 9090), _Targets)
        except OSError:
            self.skipTest("port 9090 busy")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            return subprocess.run(
                [sys.executable, "-c", cluster_checks._TARGETS_PROGRAM,
                 str(want), "0", "node", "dcgm"],
                capture_output=True, text=True, timeout=30,
                env={**os.environ, "HEAD_HOST": head_host},
            )
        finally:
            server.shutdown()
            server.server_close()

    @staticmethod
    def _t(job, inst, health="up"):
        return {"labels": {"job": job, "instance": inst}, "health": health}

    def _both(self, job, port, node1_health="up"):
        """One job's target on node-0 and node-1."""
        return [self._t(job, f"node-0:{port}"),
                self._t(job, f"node-1:{port}", node1_health)]

    def test_every_node_scraped_passes(self):
        r = self._run(self._both("node", 9100) + self._both("dcgm", 9400), 2)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("targets OK", r.stdout)

    def test_head_scraping_only_itself_fails(self):
        """The /etc/hosts fallback: post_start.sh found no peers."""
        r = self._run(
            [self._t("node", "node-0:9100"), self._t("dcgm", "node-0:9400")], 2,
        )
        self.assertEqual(r.returncode, 1)
        self.assertIn("node 1/2", r.stdout)

    def test_down_worker_fails(self):
        r = self._run(self._both("node", 9100, "down") + self._both("dcgm", 9400), 2)
        self.assertEqual(r.returncode, 1)

    def test_two_scrapes_of_one_node_are_not_two_nodes(self):
        twice = [self._t("node", "node-0:9100"), self._t("node", "node-0:9100")]
        dcgm_twice = [self._t("dcgm", "node-0:9400"), self._t("dcgm", "node-0:9400")]
        r = self._run(twice + dcgm_twice, 2)
        self.assertEqual(r.returncode, 1, r.stdout)

    def _exporter(self):
        """A loopback exporter on a free port; returns the port."""
        server = http.server.HTTPServer(("127.0.0.1", 0), _Targets)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def _down(self, job, inst, error):
        t = self._t(job, inst, "down")
        t["lastError"] = f'Get "http://{inst}/metrics": {error}'
        return t

    def _head_cut_off(self, error="context deadline exceeded", loopback=True):
        """Every target down; node-0's own exporters on loopback or not."""
        node, dcgm = (self._exporter(), self._exporter()) if loopback else (1, 2)
        return [
            self._down("node", f"node-0:{node}", error),
            self._down("node", "node-1:9100", error),
            self._down("dcgm", f"node-0:{dcgm}", error),
            self._down("dcgm", "node-1:9400", error),
        ]

    def test_head_cut_off_from_its_own_cluster_address_is_unverified(self):
        """2026-12-20: node-0 timed out scraping node-0 while node_exporter
        and dcgm-exporter ran; slurmd could not reach slurmctld on node-0."""
        r = self._run(self._head_cut_off(), 2, head_host="node-0")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(cluster_checks.CLUSTER_NETWORK_UNVERIFIED, r.stdout)
        self.assertIn("node 0/2, dcgm 0/2", r.stdout)

    def test_refused_own_target_fails(self):
        """An exporter not listening on the cluster address is the image."""
        r = self._run(self._head_cut_off("connect: connection refused"), 2,
                      head_host="node-0")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn(cluster_checks.CLUSTER_NETWORK_UNVERIFIED, r.stdout)

    def test_exporter_dead_on_loopback_fails(self):
        r = self._run(self._head_cut_off(loopback=False), 2, head_host="node-0")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn(cluster_checks.CLUSTER_NETWORK_UNVERIFIED, r.stdout)

    def test_only_a_worker_unreachable_fails(self):
        r = self._run(
            self._both("node", 9100) + [
                self._t("dcgm", "node-0:9400"),
                self._down("dcgm", "node-1:9400", "context deadline exceeded"),
            ],
            2, head_host="node-0",
        )
        self.assertEqual(r.returncode, 1)
        self.assertNotIn(cluster_checks.CLUSTER_NETWORK_UNVERIFIED, r.stdout)

    def test_head_command_names_the_head(self):
        self.assertIn("HEAD_HOST=$(hostname -s)",
                      cluster_checks.head_monitoring_command(2, 30))


class GrafanaProxyCheck(unittest.TestCase):
    HEALTH = (200, '{"database": "ok", "version": "11"}')
    USER = (200, '{"login": "runpod"}')
    QUERY = (200, '{"status": "success", "data": {"result": [{"metric": {}}]}}')

    def _check(self, responses):
        with mock.patch.object(cluster_checks, "_get", side_effect=responses) as get, \
             mock.patch.object(cluster_checks.time, "sleep"):
            ok, out = cluster_checks.run_grafana_proxy_check("pod1")
        return ok, out, [c.args[0] for c in get.call_args_list]

    def test_healthy_protected_and_querying_passes(self):
        ok, out, urls = self._check([self.HEALTH, self.USER, (401, ""), self.QUERY])
        self.assertTrue(ok, out)
        base = config.proxy_url("pod1", config.GRAFANA_PORT)
        self.assertTrue(urls[0].startswith(base))
        self.assertNotIn(config.JUPYTER_TEST_PASSWORD, out.replace("<redacted>", ""))

    def test_open_grafana_fails(self):
        ok, out, _ = self._check([self.HEALTH, self.USER, self.USER])
        self.assertFalse(ok)
        self.assertIn("not protected", out)

    def test_token_not_accepted_fails(self):
        ok, out, _ = self._check([self.HEALTH, (401, '{"message":"Unauthorized"}')])
        self.assertFalse(ok)
        self.assertIn("shared token", out)

    def test_empty_datasource_fails(self):
        empty = (200, '{"status": "success", "data": {"result": []}}')
        ok, out, _ = self._check([self.HEALTH, self.USER, (401, ""), empty])
        self.assertFalse(ok)
        self.assertIn("Prometheus datasource", out)

    def test_never_healthy_times_out(self):
        with mock.patch.object(config, "GRAFANA_PROXY_TIMEOUT", 0):
            ok, out, _ = self._check([(502, "bad gateway")])
        self.assertFalse(ok)
        self.assertIn("/api/health not ok", out)


class Orchestration(unittest.TestCase):
    NODES = [cluster.ClusterNode("p0", 0), cluster.ClusterNode("p1", 1)]

    def _patch(self, **overrides):
        defaults = dict(
            _log_attempt_header=mock.Mock(return_value=(False, "NVIDIA L4")),
            cluster_gpu_sizes=mock.Mock(return_value=[1]),
            create_cluster=mock.Mock(return_value=("cl1", "", "")),
            register_cluster=mock.Mock(),
            cleanup_cluster=mock.Mock(),
            wait_for_nodes=mock.Mock(return_value=(self.NODES, "")),
            wait_for_running=mock.Mock(
                side_effect=lambda pid, timeout=None: (
                    "RUNNING", "ok", mock.Mock(name=pid))
            ),
            pod_state=mock.Mock(return_value={"cuda_version": "12.8"}),
            run_simple_check=mock.Mock(return_value=(True, "")),
            run_grafana_proxy_check=mock.Mock(return_value=(True, "grafana check OK")),
            _run_cuda_step=mock.Mock(return_value=None),
            _run_jupyter_steps=mock.Mock(return_value=None),
            _run_hygiene_steps=mock.Mock(return_value=None),
            _run_log_scan_step=mock.Mock(return_value=None),
            dump_pod_logs=mock.Mock(),
        )
        defaults.update(overrides)
        patches = [mock.patch.object(cluster_runner, k, v) for k, v in defaults.items()]
        patches.append(mock.patch.object(config, "DWELL_SEC", 0))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return defaults

    def test_happy_path_checks_every_node_and_tears_down(self):
        m = self._patch()
        self.assertEqual(
            cluster_runner.test_cluster_pair("img", "L4", "g"), ("PASS", ""),
        )
        self.assertEqual(m["wait_for_running"].call_count, 2)
        # One shared boot deadline, so neither node gets more than the whole.
        for call in m["wait_for_running"].call_args_list:
            self.assertLessEqual(call.kwargs["timeout"], config.CLUSTER_BOOT_TIMEOUT)
        self.assertEqual(m["_run_jupyter_steps"].call_count, 2)
        m["run_grafana_proxy_check"].assert_called_once_with("p0")
        m["_run_hygiene_steps"].assert_called_once()
        m["cleanup_cluster"].assert_called_once_with("cl1")

    def test_grafana_failure_fails_and_still_tears_down(self):
        m = self._patch(run_grafana_proxy_check=mock.Mock(return_value=(False, "FAIL")))
        status, detail = cluster_runner.test_cluster_pair("img", "L4", "g")
        self.assertEqual(status, "FAIL")
        self.assertIn("node-0", detail)
        self.assertIn("Grafana", detail)
        m["cleanup_cluster"].assert_called_once_with("cl1")

    def test_head_cut_off_from_cluster_network_is_unverified(self):
        def check(endpoint, command, timeout=None):
            if "activeTargets" in command:
                return False, (f"{cluster_checks.CLUSTER_NETWORK_UNVERIFIED}: ...\n"
                               "FAIL: Prometheus is not scraping every node")
            return True, ""
        m = self._patch(run_simple_check=mock.Mock(side_effect=check))
        status, detail = cluster_runner.test_cluster_pair("img", "L4", "g")
        self.assertEqual(status, "UNVERIFIED")
        self.assertIn("node-0", detail)
        self.assertIn("cluster network", detail)
        m["run_grafana_proxy_check"].assert_not_called()
        m["dump_pod_logs"].assert_called_once()
        m["cleanup_cluster"].assert_called_once_with("cl1")

    def test_scrape_failure_without_network_marker_fails(self):
        def check(endpoint, command, timeout=None):
            if "activeTargets" in command:
                return False, "FAIL: Prometheus is not scraping every node"
            return True, ""
        self._patch(run_simple_check=mock.Mock(side_effect=check))
        status, _ = cluster_runner.test_cluster_pair("img", "L4", "g")
        self.assertEqual(status, "FAIL")

    def test_cuda_failure_skips_jupyter_on_that_node(self):
        m = self._patch(_run_cuda_step=mock.Mock(return_value=("FAIL", "CUDA broken")))
        self.assertEqual(
            cluster_runner.test_cluster_pair("img", "L4", "g"),
            ("FAIL", "node-0: CUDA broken"),
        )
        m["_run_jupyter_steps"].assert_not_called()

    def test_members_never_appearing_is_stuck(self):
        m = self._patch(wait_for_nodes=mock.Mock(return_value=(None, "only 1 of 2")))
        self.assertEqual(
            cluster_runner.test_cluster_pair("img", "L4", "g"), ("STUCK", ""),
        )
        m["cleanup_cluster"].assert_called_once_with("cl1")

    def test_gpu_not_offered_for_clusters_is_unavailable(self):
        m = self._patch(cluster_gpu_sizes=mock.Mock(return_value=[]))
        self.assertEqual(
            cluster_runner.test_cluster_pair("img", "L4", "g"), ("UNAVAILABLE", ""),
        )
        m["create_cluster"].assert_not_called()

    def test_exception_mid_run_still_tears_down(self):
        m = self._patch(_run_cuda_step=mock.Mock(side_effect=RuntimeError("x")))
        with self.assertRaises(RuntimeError):
            cluster_runner.test_cluster_pair("img", "L4", "g")
        m["cleanup_cluster"].assert_called_once_with("cl1")


class Reaper(unittest.TestCase):
    def test_only_old_smoketest_clusters(self):
        sys.argv = ["reap_clusters.py"]
        import reap_clusters
        now = 1_800_000_000
        stale = reap_clusters.stale_clusters([
            {"id": "a", "name": f"smoketest-{now - 7200}-0001-1"},
            {"id": "b", "name": f"smoketest-{now - 60}-0001-1"},
            {"id": "c", "name": "murat-cluster"},
            {"id": "d", "name": "my smoketest-1700000000-x"},
        ], now, 5400)
        self.assertEqual([s[0] for s in stale], ["a"])


class ClusterPriceCap(unittest.TestCase):
    """CLUSTER_MAX_NODE_PRICE: a GPU type over the cap is never created; it
    reads as no capacity, so the run falls back instead of buying it."""

    def _create(self, *, cap, price):
        created = []

        def fake(*_a, cluster_type, **_k):
            created.append(cluster_type)
            return "cl1", "", ""

        with mock.patch.object(config, "CLUSTER_MAX_NODE_PRICE", cap), \
             mock.patch.object(cluster_runner, "node_price", return_value=price), \
             mock.patch.object(cluster_runner, "create_cluster", side_effect=fake), \
             mock.patch.object(config, "CLUSTER_TYPES_OVERRIDE", ""):
            out = cluster_runner._create_cluster_with_retries(
                "img", "NVIDIA B300 SXM6 AC", "g", 2, 8,
            )
        return out, created

    def test_over_the_cap_is_no_capacity_and_creates_nothing(self):
        out, created = self._create(cap=20.0, price=86.304)
        self.assertEqual(out, (None, "UNAVAILABLE", ""))
        self.assertEqual(created, [])

    def test_unknown_price_under_a_cap_is_not_bought(self):
        out, created = self._create(cap=20.0, price=None)
        self.assertEqual((out[1], created), ("UNAVAILABLE", []))

    def test_under_the_cap_is_created(self):
        out, created = self._create(cap=20.0, price=17.184)
        self.assertEqual(out[0], "cl1")
        self.assertTrue(created)

    def test_no_cap_by_default(self):
        out, _ = self._create(cap=0.0, price=86.304)
        self.assertEqual(out[0], "cl1")


if __name__ == "__main__":
    unittest.main()


class ClusterTypes(unittest.TestCase):
    """Dev refused TRAINING clusters for a GPU it deploys fine as SLURM."""

    def setUp(self):
        self._saved = dict(config.GROUP_CLUSTER_TYPES)
        config.GROUP_CLUSTER_TYPES.clear()

    def tearDown(self):
        config.GROUP_CLUSTER_TYPES.clear()
        config.GROUP_CLUSTER_TYPES.update(self._saved)

    def test_input_carries_the_type(self):
        body = cluster.create_cluster_input(
            "img", "NVIDIA L4", "n", node_count=2, gpus_per_node=1,
            cluster_type="SLURM",
        )
        self.assertEqual(body["type"], "SLURM")

    def test_default_is_standard_then_slurm(self):
        with mock.patch.object(config, "CLUSTER_TYPES_OVERRIDE", ""):
            self.assertEqual(cluster.cluster_types_for("g"), ("TRAINING", "SLURM"))

    def test_env_override_wins_over_the_manifest(self):
        config.GROUP_CLUSTER_TYPES["g"] = ("TRAINING",)
        with mock.patch.object(config, "CLUSTER_TYPES_OVERRIDE", "slurm, ray"):
            self.assertEqual(cluster.cluster_types_for("g"), ("SLURM", "RAY"))

    def test_parse_rejects_unknown_and_empty(self):
        with self.assertRaises(ValueError):
            cluster.parse_cluster_types(["TRAINING", "STANDARD"], "x")
        with self.assertRaises(ValueError):
            cluster.parse_cluster_types([], "x")
        self.assertEqual(
            cluster.parse_cluster_types(["slurm", "SLURM", "training"], "x"),
            ("SLURM", "TRAINING"),
        )

    def _create(self, results):
        calls = []

        def fake(*_a, cluster_type, **_k):
            calls.append(cluster_type)
            return results[cluster_type]

        with mock.patch.object(cluster_runner, "create_cluster", side_effect=fake), \
             mock.patch.object(config, "CLUSTER_TYPES_OVERRIDE", ""), \
             mock.patch.object(config, "CREATE_RETRIES", 1):
            out = cluster_runner._create_cluster_with_retries(
                "img", "NVIDIA L4", "g", 2, 1,
            )
        return out, calls

    def test_refused_standard_falls_back_to_slurm(self):
        out, calls = self._create({
            "TRAINING": (None, "UNAVAILABLE", "Insufficient resources"),
            "SLURM": ("cl-slurm", "", ""),
        })
        self.assertEqual(out, ("cl-slurm", "", ""))
        self.assertEqual(calls, ["TRAINING", "SLURM"])

    def test_standard_success_never_tries_slurm(self):
        out, calls = self._create({"TRAINING": ("cl1", "", ""), "SLURM": ("x", "", "")})
        self.assertEqual(out[0], "cl1")
        self.assertEqual(calls, ["TRAINING"])

    def test_all_refused_reports_the_last_verdict(self):
        out, _ = self._create({
            "TRAINING": (None, "FATAL", "some bug"),
            "SLURM": (None, "UNAVAILABLE", "Insufficient resources"),
        })
        self.assertEqual(out[:2], (None, "UNAVAILABLE"))


class ExcludedDataCenter(unittest.TestCase):
    """createCluster still places on a stopped dev host (K3S-POC)."""

    NODES = [cluster.ClusterNode("p0", 0), cluster.ClusterNode("p1", 1)]

    def _dc(self, dcs, excluded="K3S-POC"):
        with mock.patch.object(config, "CLUSTER_EXCLUDE_DATA_CENTERS", excluded), \
             mock.patch.object(cluster_runner, "pod_state",
                               side_effect=lambda pid: {"data_center": dcs[pid]}):
            return cluster_runner._excluded_data_center(self.NODES)

    def test_dead_host_is_caught(self):
        self.assertEqual(self._dc({"p0": "SPACE-1", "p1": "K3S-POC"}), "K3S-POC")

    def test_healthy_placement_passes(self):
        self.assertEqual(self._dc({"p0": "SPACE-1", "p1": "SPACE-1"}), "")

    def test_empty_list_disables_the_check(self):
        self.assertEqual(self._dc({"p0": "K3S-POC", "p1": "K3S-POC"}, excluded=""), "")


class SlurmOnlyOnSlurmClusters(unittest.TestCase):
    """The Slurm check runs when the cluster was created as SLURM, and a
    TRAINING fallback must not show it as passed."""

    NODES = Orchestration.NODES
    _patch = Orchestration._patch

    def _attempt(self, types):
        m = self._patch()
        with mock.patch.object(config, "CLUSTER_TYPES_OVERRIDE", types):
            status = cluster_runner.test_cluster_pair("img", "L4", "g")
        labels = [c.args[1] for c in m["run_simple_check"].call_args_list]
        rows = {row[0]: row[1:] for row in cluster_report.REPORTS[-1]._table()[1]}
        return status, labels, rows

    def setUp(self):
        saved = list(cluster_report.REPORTS)
        self.addCleanup(cluster_report.REPORTS.__setitem__, slice(None), saved)

    def test_slurm_cluster_runs_the_slurm_check_on_the_head(self):
        status, cmds, rows = self._attempt("SLURM")
        self.assertEqual(status, ("PASS", ""))
        self.assertEqual(sum("srun -N2" in c for c in cmds), 1)
        self.assertEqual(rows["Slurm: nodes idle, srun on all"], ["ok", "-"])
        keys = list(rows)
        self.assertEqual(keys.index("Slurm: nodes idle, srun on all"),
                         keys.index("Grafana via proxy :8889") + 1)

    def test_training_fallback_has_no_slurm_row(self):
        _, cmds, rows = self._attempt("TRAINING")
        self.assertFalse(any("srun" in c for c in cmds))
        self.assertNotIn("Slurm: nodes idle, srun on all", rows)


class SlurmLogScan(unittest.TestCase):
    """Only a new slurmctld's missing-state lines, slurmd's container cgroup
    lines, the platform's per-node slurm.conf hash warning and a worker's
    registration attempts before the controller listens are expected;
    the image ships the Slurm a SLURM cluster runs, so its other errors are
    findings."""

    FIRST_BOOT = [
        "Starting Jupyter Lab...",
        "slurmctld: error: Could not open node state file "
        "/var/spool/slurmctld/node_state: No such file or directory",
        "slurmctld: error: NOTE: Trying backup state save file. "
        "Information may be lost!",
        "[cluster] post-start complete",
    ]

    def _scan(self, lines):
        with mock.patch.object(checks, "fetch_pod_logs_api", return_value=lines), \
             mock.patch.object(api, "load_api_key", return_value="k"):
            return checks.scan_pod_logs_for_errors("p")

    def test_first_boot_state_lines_are_ignored(self):
        ok, report = self._scan(self.FIRST_BOOT)
        self.assertTrue(ok, report)
        self.assertIn("2 expected line(s) ignored", report)

    def test_container_cgroup_lines_are_ignored(self):
        cgroup = [
            "[2026-11-11T07:49:25.426] error: Cannot find slurmd cpu cgroup",
            "[2026-11-11T07:49:25.427] error: Cannot find slurmd memory cgroup",
        ]
        ok, report = self._scan(self.FIRST_BOOT + cgroup)
        self.assertTrue(ok, report)
        self.assertIn("4 expected line(s) ignored", report)

    def test_cgroup_lines_match_any_timestamp_or_prefix(self):
        variants = [
            "[2027-03-01T23:59:59.999] error: Cannot find slurmd cpu cgroup",
            "error: Cannot find slurmd memory cgroup",
            "slurmd: error: Cannot find slurmd cpu cgroup",
        ]
        ok, report = self._scan(variants)
        self.assertTrue(ok, report)

    def test_platform_slurm_conf_hash_warning_is_ignored(self):
        conf = ("[2026-12-02T16:17:40.242] error: Node node-1 appears to have "
                "a different slurm.conf than the slurmctld.  This could cause "
                "issues with communication and functionality.  Please review "
                "both files and make sure they are the same.  If this is "
                "expected ignore, and set DebugFlags=NO_CONF_HASH in your "
                "slurm.conf.")
        ok, report = self._scan(self.FIRST_BOOT + [conf])
        self.assertTrue(ok, report)
        self.assertIn("3 expected line(s) ignored", report)

    def test_worker_booting_before_the_controller_is_ignored(self):
        early = [
            "[2026-12-04T13:47:32.510] error: Unable to register: "
            "Unable to contact slurm controller (connect failure)",
            "[2026-12-04T13:47:44.798] error: Unable to register: "
            "Unable to contact slurm controller (connect failure)",
        ]
        ok, report = self._scan(self.FIRST_BOOT + early)
        self.assertTrue(ok, report)
        self.assertIn("4 expected line(s) ignored", report)

    def test_platform_job_accounting_without_storage_is_ignored(self):
        acct = ("[2026-12-20T15:12:23.318] error: "
                "Job accounting information gathered, but not stored")
        ok, report = self._scan(self.FIRST_BOOT + [acct])
        self.assertTrue(ok, report)
        self.assertIn("3 expected line(s) ignored", report)

    def test_other_job_accounting_errors_fail(self):
        other = ("[2026-12-20T15:12:23.318] error: "
                 "Job accounting information gathered, but not stored: "
                 "slurmdbd unreachable")
        ok, _ = self._scan([other])
        self.assertFalse(ok)

    def test_other_register_errors_fail(self):
        other = ("[2026-12-04T13:47:32.510] error: Unable to register: "
                 "Zero Bytes were transmitted or received")
        ok, _ = self._scan([other])
        self.assertFalse(ok)

    def test_other_slurm_conf_errors_fail(self):
        other = ("[2026-12-02T16:17:40.242] error: "
                 "Node node-1 has low real_memory size")
        ok, _ = self._scan([other])
        self.assertFalse(ok)

    def test_other_cgroup_errors_fail(self):
        other = ("[2026-11-11T07:49:25.426] error: "
                 "Cannot find slurmd cpu cgroup: oom")
        ok, _ = self._scan([other])
        self.assertFalse(ok)

    def test_other_slurm_errors_fail(self):
        pmix = ("slurmctld: error:  mpi/pmix_v5: init: (null) [0]: "
                "mpi_pmix.c:193: pmi/pmix: can not load PMIx library")
        ok, report = self._scan(self.FIRST_BOOT + [pmix])
        self.assertFalse(ok)
        self.assertIn("PMIx", report)
        self.assertNotIn("node_state", report)


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class SlurmCheck(unittest.TestCase):
    """slurm_check_command against fake sinfo / srun on PATH."""

    def _run(self, sinfo_out, srun_out, srun_rc=0):
        bindir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, bindir)
        fakes = (("sinfo", sinfo_out, 0), ("srun", srun_out, srun_rc))
        for name, lines, rc in fakes:
            path = os.path.join(bindir, name)
            echoes = "".join(f"echo {shlex.quote(line)}\n" for line in lines)
            with open(path, "w") as fh:
                fh.write(f"#!/bin/bash\n{echoes}exit {rc}\n")
            os.chmod(path, 0o755)
        env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}
        return subprocess.run(
            ["bash", "-c", cluster_checks.slurm_check_command(2, 1)],
            capture_output=True, text=True, env=env, timeout=30,
        )

    def test_all_idle_and_srun_everywhere_passes(self):
        r = self._run(["node-0 idle", "node-1 idle"], ["node-0", "node-1"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("slurm OK", r.stdout)

    def test_unresponsive_node_fails(self):
        r = self._run(["node-0 idle", "node-1 idle*"], ["node-0", "node-1"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("1 of 2 Slurm nodes idle", r.stdout)

    def test_srun_missing_a_node_fails(self):
        r = self._run(["node-0 idle", "node-1 idle"], ["node-0"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("did not run on node-1", r.stdout)

    def test_srun_error_fails(self):
        r = self._run(["node-0 idle", "node-1 idle"], ["srun: error: x"], srun_rc=1)
        self.assertEqual(r.returncode, 1)
        self.assertIn("srun exited 1", r.stdout)


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class WaitsAreBoundedByTime(unittest.TestCase):
    """A wait that counts attempts instead of seconds outlived the head
    check's SSH timeout on a real cluster: the check was killed mid-stage
    and the log only said "timed out", never which stage was stuck."""

    def _run(self, script, shell="bash", **fakes):
        bindir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, bindir)
        for name, body in fakes.items():
            path = os.path.join(bindir, name)
            with open(path, "w") as fh:
                fh.write(f"#!/bin/bash\n{body}\n")
            os.chmod(path, 0o755)
        env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}
        return subprocess.run(
            [shell, "-c", script], capture_output=True, text=True,
            env=env, timeout=60,
        )

    @staticmethod
    def _status(*lines):
        return "".join(f"echo {shlex.quote(line)}\n" for line in lines)

    def test_worker_with_exporters_running_passes(self):
        r = self._run(
            cluster_checks.worker_monitoring_command(5),
            supervisorctl=self._status(
                "dcgm-exporter  RUNNING   pid 1", "node_exporter  RUNNING   pid 2",
                "grafana  STOPPED   Not started", "prometheus  STOPPED   Not started",
            ),
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("worker monitoring OK", r.stdout)

    def test_program_name_must_match_exactly(self):
        """grafana-proxy RUNNING must not stand in for grafana."""
        r = self._run(
            cluster_checks._supervisor_wait_snippet(("grafana",), 1),
            supervisorctl=self._status(
                "grafana  STOPPED   Not started", "grafana-proxy  RUNNING   pid 3",
            ),
        )
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL: not RUNNING after 1s: grafana", r.stdout)

    def test_slow_supervisorctl_does_not_stretch_the_wait(self):
        programs = ("a", "b", "c")
        start = time.monotonic()
        r = self._run(
            cluster_checks._supervisor_wait_snippet(programs, 3),
            supervisorctl="sleep 1; echo 'a  STARTING'",
        )
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL: not RUNNING after 3s: a b c", r.stdout)
        self.assertLess(time.monotonic() - start, 8)

    def test_stuck_grafana_fails_on_its_own_stage(self):
        running = self._status(*(
            f"{p}  RUNNING   pid 1" for p in cluster_checks.HEAD_PROGRAMS
        ))
        start = time.monotonic()
        r = self._run(
            cluster_checks.head_monitoring_command(2, 4),
            supervisorctl=running, curl="sleep 3; exit 28",
        )
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL: Grafana /api/health not ok", r.stdout)
        self.assertLess(time.monotonic() - start, 12)

    @unittest.skipUnless(shutil.which("dash"), "needs dash")
    def test_waits_end_under_a_posix_shell(self):
        """Direct SSH runs the command under the login shell, not bash. With
        $SECONDS the deadline never came under dash and the wait spun until
        the SSH timeout, the same hang as the head check."""
        start = time.monotonic()
        for script, fakes in (
            (cluster_checks.slurm_check_command(2, 2),
             {"sinfo": self._status("node-0 idle", "node-1 down")}),
            (cluster_checks._supervisor_wait_snippet(("a",), 2),
             {"supervisorctl": "echo 'a  STARTING'"}),
        ):
            r = self._run(script, shell="dash", **fakes)
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("FAIL:", r.stdout)
            self.assertNotIn("unexpected operator", r.stderr)
        self.assertLess(time.monotonic() - start, 15)

    def test_each_stage_announces_its_wait(self):
        """Printed before waiting, so a killed check still shows the stage."""
        cmd = cluster_checks.head_monitoring_command(2, 30)
        for marker in ("waiting up to 30s for supervisord",
                       "grafana /api/health",
                       "waiting up to 30s for Prometheus"):
            self.assertIn(marker, cmd)


class ReportCard(unittest.TestCase):
    """The per-cluster table printed after each attempt and under SUMMARY."""

    NODES = Orchestration.NODES
    _patch = Orchestration._patch

    def _last(self):
        return cluster_report.REPORTS[-1]

    def setUp(self):
        saved = list(cluster_report.REPORTS)
        self.addCleanup(cluster_report.REPORTS.__setitem__, slice(None), saved)

    def _rows(self):
        return {row[0]: row[1:] for row in self._last()._table()[1]}

    def test_pass_fills_every_node(self):
        self._patch()
        cluster_runner.test_cluster_pair("img", "L4", "g")
        rows = self._rows()
        self.assertEqual(self._last().verdict, "PASS")
        self.assertEqual(rows["hostname / rank"], ["ok", "ok"])
        self.assertEqual(rows["Grafana via proxy :8889"], ["ok", "-"])
        self.assertEqual(rows["log scan"][0], "ok")

    def test_failure_shows_where_it_stopped(self):
        self._patch(run_grafana_proxy_check=mock.Mock(return_value=(False, "x")))
        cluster_runner.test_cluster_pair("img", "L4", "g")
        rows = self._rows()
        self.assertEqual(rows["Grafana via proxy :8889"], ["FAIL", "-"])
        self.assertEqual(rows["log scan"], ["not run", "not run"])
        text = "\n".join(self._last().render_text())
        self.assertIn("stopped at: node-0: Grafana", text)

    def test_no_cluster_no_card(self):
        before = len(cluster_report.REPORTS)
        self._patch(cluster_gpu_sizes=mock.Mock(return_value=[]))
        cluster_runner.test_cluster_pair("img", "L4", "g")
        self.assertEqual(len(cluster_report.REPORTS), before)
