"""ComfyUI-Manager refreshes its node list from api.comfy.org in the background
after boot. A non-JSON page from that service is not an image fault; any other
Manager error, including a TLS or connection failure from the pod, is."""

import unittest
from unittest import mock

from runpod_smoke import api, checks

REGISTRY_PAGE = (
    "[ERROR] [ComfyUI-Manager] An error occurred while fetching "
    "'https://api.comfy.org/nodes?page=68&limit=30&comfyui_version=v0.44.0"
    "&form_factor=git-linux': Expecting value: line 1 column 1 (char 0)"
)


class ManagerRegistryLogScan(unittest.TestCase):

    def _scan(self, lines):
        with mock.patch.object(checks, "fetch_pod_logs_api", return_value=lines), \
             mock.patch.object(api, "load_api_key", return_value="k"):
            return checks.scan_pod_logs_for_errors("p")

    def test_non_json_registry_page_is_ignored(self):
        ok, report = self._scan(["ComfyUI is READY on port 8188", REGISTRY_PAGE])
        self.assertTrue(ok, report)
        self.assertIn("1 expected line(s) ignored", report)

    def test_registry_connection_failure_fails(self):
        line = REGISTRY_PAGE.replace(
            "Expecting value: line 1 column 1 (char 0)",
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
        ok, _ = self._scan([line])
        self.assertFalse(ok)

    def test_non_json_page_from_another_host_fails(self):
        line = REGISTRY_PAGE.replace("https://api.comfy.org/nodes?",
                                     "https://example.com/nodes?")
        ok, _ = self._scan([line])
        self.assertFalse(ok)

    def test_other_manager_errors_fail(self):
        ok, _ = self._scan(
            ["[ERROR] [ComfyUI-Manager] Failed to install node: pip exited 1"])
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
