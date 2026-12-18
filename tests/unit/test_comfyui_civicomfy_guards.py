"""The smoke harness's Civicomfy folder guards on ComfyUI test pods.

The image carries no patch on Civicomfy, so these requests are what fail when
an upstream release lets its folder routes leave ComfyUI's model folders.
"""

import json
import unittest
from unittest import mock

from runpod_smoke import comfyui

BASE = "https://pod1-8188.proxy.runpod.net"
REFUSED = (400, b'{"error": "Root not allowed", "status_code": 400}')


class FakeCivicomfy:
    """Answers like Civicomfy 2.0.1; each flag breaks one rule."""

    def __init__(self, list_any_root=False, create_anywhere=False, missing=False):
        self.list_any_root = list_any_root
        self.create_anywhere = create_anywhere
        self.missing = missing
        self.created = []

    def __call__(self, url, data=None, timeout=30, **_kwargs):
        if self.missing:
            return 404, b"404: Not Found"
        path = url[len(BASE):]
        if path.startswith("/civitai/model_dirs?"):
            if self.list_any_root:
                return 200, b'{"base_dir": "/tmp", "subdirs": [""]}'
            return REFUSED
        if path == "/civitai/create_dir":
            body = json.loads(data)
            if self.create_anywhere:
                self.created.append(body["root"])
                return 200, b'{"success": true}'
            return REFUSED
        return 404, b"404: Not Found"


class CivicomfyGuards(unittest.TestCase):
    def run_check(self, fake):
        lines = []
        with mock.patch.object(comfyui, "_request", fake):
            ok = comfyui._check_civicomfy_guards(BASE, lines.append)
        return ok, "\n".join(lines)

    def test_the_image_s_behaviour_passes(self):
        ok, log = self.run_check(FakeCivicomfy())
        self.assertTrue(ok, log)
        self.assertIn("OK: Civicomfy refuses listing a folder outside models/ (HTTP 400)", log)
        self.assertIn("OK: Civicomfy refuses creating a folder in custom_nodes (HTTP 400)", log)

    def test_listing_any_root_fails(self):
        ok, log = self.run_check(FakeCivicomfy(list_any_root=True))
        self.assertFalse(ok)
        self.assertIn("listing a folder outside models/' returned HTTP 200", log)

    def test_creating_in_custom_nodes_fails(self):
        fake = FakeCivicomfy(create_anywhere=True)
        ok, log = self.run_check(fake)
        self.assertFalse(ok)
        self.assertIn("creating a folder in custom_nodes' returned HTTP 200", log)
        self.assertEqual(fake.created, ["/workspace/runpod-slim/ComfyUI/custom_nodes"])

    def test_civicomfy_not_loaded_fails(self):
        ok, log = self.run_check(FakeCivicomfy(missing=True))
        self.assertFalse(ok)
        self.assertIn("returned HTTP 404", log)

    def test_a_400_for_another_reason_fails(self):
        def bad_json(_url, data=None, timeout=30, **_kwargs):
            return 400, b'{"error": "Invalid JSON body"}'
        ok, log = self.run_check(bad_json)
        self.assertFalse(ok)
        self.assertIn("Invalid JSON body", log)

    def test_a_request_error_fails(self):
        def unreachable(*_args, **_kwargs):
            raise OSError("connection reset")
        ok, log = self.run_check(unreachable)
        self.assertFalse(ok)
        self.assertIn("request errored: connection reset", log)


if __name__ == "__main__":
    unittest.main()
