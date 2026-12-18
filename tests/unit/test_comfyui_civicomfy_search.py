"""The smoke harness's Civicomfy search check on ComfyUI test pods.

Civicomfy 1.x searched with a revoked Meilisearch key, so every search in the
image failed; these requests are what notice a search that finds nothing. A
Civitai outage or rate limit is retried and then reported as UNVERIFIED.
"""

import json
import unittest
from unittest import mock

from runpod_smoke import comfyui

BASE = "https://pod1-8188.proxy.runpod.net"
HIT = {"id": 618692, "name": "FLUX", "type": "Checkpoint"}


class FakeCivicomfy:
    """Answers like Civicomfy 2.0.1; each argument breaks one route."""

    def __init__(self, search=(), discover=()):
        # Replies served in order before the route starts answering normally.
        self.search = list(search)
        self.discover = list(discover)
        self.bodies = []

    def __call__(self, url, data=None, timeout=30, **_kwargs):
        path = url[len(BASE):]
        if path == "/civitai/search":
            self.bodies.append(json.loads(data))
            return self._next(self.search, {"items": [HIT], "metadata": {}})
        if path.startswith("/civicomfy/discover/search?"):
            return self._next(self.discover, {"items": [HIT], "next_cursor": None})
        return 404, b"404: Not Found"

    @staticmethod
    def _next(queue, ok):
        if not queue:
            return 200, json.dumps(ok).encode()
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


RATE_LIMITED = (429, b'{"error": "Rate limited by Civitai", "status_code": 429}')
CIVITAI_DOWN = (502, b'{"error": "Civitai search failed (HTTP 503)", "status_code": 502}')


class CivicomfySearch(unittest.TestCase):
    def run_check(self, fake):
        lines = []
        with mock.patch.object(comfyui, "_request", fake), \
                mock.patch.object(comfyui.time, "sleep") as sleep:
            status, detail = comfyui._check_civicomfy_search(BASE, lines.append)
        self.sleeps = sleep.call_count
        return status, detail, "\n".join(lines)

    def test_the_image_s_behaviour_passes(self):
        fake = FakeCivicomfy()
        status, _detail, log = self.run_check(fake)
        self.assertEqual(status, "PASS", log)
        self.assertIn("OK: Civicomfy search found 1 model(s) for 'flux'", log)
        self.assertIn("OK: Civicomfy Discover search found 1 model(s) for 'flux'", log)
        self.assertEqual(fake.bodies[0]["query"], "flux")
        self.assertEqual(self.sleeps, 0)

    def test_the_1x_revoked_key_failure_fails(self):
        # 1.x: Meili 403 invalid_api_key, then a TypeError in its error handler.
        status, detail, log = self.run_check(FakeCivicomfy(search=[(500, b"")]))
        self.assertEqual(status, "FAIL")
        self.assertIn("Civicomfy search returned HTTP 500", log)
        self.assertFalse(detail.startswith(comfyui.CIVICOMFY_UNVERIFIED))
        self.assertEqual(self.sleeps, 0)

    def test_no_results_fails(self):
        empty = (200, b'{"items": [], "next_cursor": null}')
        status, _detail, log = self.run_check(FakeCivicomfy(discover=[empty]))
        self.assertEqual(status, "FAIL")
        self.assertIn("Civicomfy Discover search returned HTTP 200", log)

    def test_a_non_json_reply_fails(self):
        status, _detail, log = self.run_check(FakeCivicomfy(search=[(200, b"<html>login</html>")]))
        self.assertEqual(status, "FAIL")
        self.assertIn("returned HTTP 200", log)

    def test_civicomfy_not_loaded_fails(self):
        def missing(_url, data=None, timeout=30, **_kwargs):
            return 404, b"404: Not Found"
        status, _detail, log = self.run_check(missing)
        self.assertEqual(status, "FAIL")
        self.assertIn("returned HTTP 404", log)
        self.assertEqual(self.sleeps, 0)

    def test_a_rate_limit_that_clears_passes(self):
        fake = FakeCivicomfy(search=[RATE_LIMITED, CIVITAI_DOWN])
        status, _detail, log = self.run_check(fake)
        self.assertEqual(status, "PASS", log)
        self.assertIn("attempt 1/4: HTTP 429", log)
        self.assertIn("attempt 2/4: HTTP 502", log)
        self.assertEqual(self.sleeps, 2)

    def test_a_dropped_connection_that_clears_passes(self):
        fake = FakeCivicomfy(discover=[OSError("connection reset")])
        status, _detail, log = self.run_check(fake)
        self.assertEqual(status, "PASS", log)
        self.assertIn("attempt 1/4: request errored: connection reset", log)

    def test_civitai_down_on_every_attempt_is_unverified(self):
        fake = FakeCivicomfy(search=[CIVITAI_DOWN] * 4)
        status, detail, log = self.run_check(fake)
        self.assertEqual(status, "UNVERIFIED")
        self.assertTrue(detail.startswith(comfyui.CIVICOMFY_UNVERIFIED), detail)
        self.assertIn("HTTP 502", detail)
        self.assertEqual(len(fake.bodies), 4)
        self.assertEqual(self.sleeps, 3)

    def test_a_request_error_on_every_attempt_is_unverified(self):
        def unreachable(*_args, **_kwargs):
            raise OSError("connection reset")
        status, detail, _log = self.run_check(unreachable)
        self.assertEqual(status, "UNVERIFIED")
        self.assertIn("request errored: connection reset", detail)


class FunctionalCheckOutcome(unittest.TestCase):
    """A Civitai outage still lets generation run, then reports UNVERIFIED."""

    def run_check(self, search):
        mocks = {
            "_wait_for_system_stats": mock.Mock(return_value=True),
            "_load_json": mock.Mock(return_value=[]),
            "_wait_for_routes": mock.Mock(return_value=True),
            "_check_download_guards": mock.Mock(return_value=True),
            "_check_civicomfy_guards": mock.Mock(return_value=True),
            "_check_civicomfy_search": mock.Mock(return_value=search),
            "_wait_for_checkpoints": mock.Mock(return_value=True),
            "_request": mock.Mock(return_value=(200, b'{"prompt_id": "p1"}')),
            "_wait_for_image": mock.Mock(return_value={"filename": "x.png"}),
            "_validate_image": mock.Mock(return_value=True),
        }
        with mock.patch.multiple(comfyui, **mocks):
            ok, detail = comfyui.run_comfyui_check("pod1", save_dir="", tag="pod1")
        return ok, detail, mocks

    def test_unverified_search_still_generates_and_reports_unverified(self):
        unverified = f"{comfyui.CIVICOMFY_UNVERIFIED}: search HTTP 502"
        ok, detail, mocks = self.run_check(("UNVERIFIED", unverified))
        self.assertFalse(ok)
        self.assertEqual(detail, unverified)
        mocks["_validate_image"].assert_called_once()

    def test_failed_search_stops_before_generation(self):
        ok, detail, mocks = self.run_check(("FAIL", "Civicomfy search returned no models: HTTP 500"))
        self.assertFalse(ok)
        self.assertIn("HTTP 500", detail)
        mocks["_wait_for_image"].assert_not_called()

    def test_passing_search_passes(self):
        ok, detail, _mocks = self.run_check(("PASS", ""))
        self.assertTrue(ok, detail)


if __name__ == "__main__":
    unittest.main()
