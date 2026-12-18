"""The smoke harness's Civicomfy search check on ComfyUI test pods.

Civicomfy 1.x searched with a revoked Meilisearch key, so every search in the
image failed; these requests are what notice a search that finds nothing.
"""

import json
import unittest
from unittest import mock

from runpod_smoke import comfyui

BASE = "https://pod1-8188.proxy.runpod.net"
HIT = {"id": 618692, "name": "FLUX", "type": "Checkpoint"}


class FakeCivicomfy:
    """Answers like Civicomfy 2.0.1; each argument breaks one route."""

    def __init__(self, search=None, discover=None):
        self.search = search
        self.discover = discover
        self.bodies = []

    def __call__(self, url, data=None, timeout=30, **_kwargs):
        path = url[len(BASE):]
        if path == "/civitai/search":
            self.bodies.append(json.loads(data))
            return self.search or (200, json.dumps({"items": [HIT], "metadata": {}}).encode())
        if path.startswith("/civicomfy/discover/search?"):
            return self.discover or (200, json.dumps({"items": [HIT], "next_cursor": None}).encode())
        return 404, b"404: Not Found"


class CivicomfySearch(unittest.TestCase):
    def run_check(self, fake):
        lines = []
        with mock.patch.object(comfyui, "_request", fake):
            ok = comfyui._check_civicomfy_search(BASE, lines.append)
        return ok, "\n".join(lines)

    def test_the_image_s_behaviour_passes(self):
        fake = FakeCivicomfy()
        ok, log = self.run_check(fake)
        self.assertTrue(ok, log)
        self.assertIn("OK: Civicomfy search found 1 model(s) for 'flux'", log)
        self.assertIn("OK: Civicomfy Discover search found 1 model(s) for 'flux'", log)
        self.assertEqual(fake.bodies[0]["query"], "flux")

    def test_the_1x_revoked_key_failure_fails(self):
        # 1.x: Meili 403 invalid_api_key, then a TypeError in its error handler.
        ok, log = self.run_check(FakeCivicomfy(search=(500, b"")))
        self.assertFalse(ok)
        self.assertIn("Civicomfy search returned HTTP 500", log)

    def test_a_rejected_search_fails(self):
        reply = b'{"error": "Civitai search failed (HTTP 403)", "status_code": 403}'
        ok, log = self.run_check(FakeCivicomfy(search=(502, reply)))
        self.assertFalse(ok)
        self.assertIn("HTTP 403", log)

    def test_no_results_fails(self):
        ok, log = self.run_check(FakeCivicomfy(discover=(200, b'{"items": [], "next_cursor": null}')))
        self.assertFalse(ok)
        self.assertIn("Civicomfy Discover search returned HTTP 200", log)

    def test_a_non_json_reply_fails(self):
        ok, log = self.run_check(FakeCivicomfy(search=(200, b"<html>login</html>")))
        self.assertFalse(ok)
        self.assertIn("returned HTTP 200", log)

    def test_civicomfy_not_loaded_fails(self):
        def missing(_url, data=None, timeout=30, **_kwargs):
            return 404, b"404: Not Found"
        ok, log = self.run_check(missing)
        self.assertFalse(ok)
        self.assertIn("returned HTTP 404", log)

    def test_a_request_error_fails(self):
        def unreachable(*_args, **_kwargs):
            raise OSError("connection reset")
        ok, log = self.run_check(unreachable)
        self.assertFalse(ok)
        self.assertIn("request errored: connection reset", log)


if __name__ == "__main__":
    unittest.main()
