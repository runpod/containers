"""The smoke harness's FileBrowser check on ComfyUI test pods.

FileBrowser is public on 8080 and test_ports only proves something answers
there, so this check is what fails when it serves /workspace without the pod's
FILEBROWSER_PASSWORD.
"""

import unittest
from unittest import mock

from runpod_smoke import comfyui, config, runner

SESSION = "filebrowser_quantum_jwt=token"


class FakeFileBrowser:
    """Answers like Quantum behind the proxy; each flag breaks one rule."""

    def __init__(self, open_listing=False, accept_any=False, no_cookie=False):
        self.open_listing = open_listing
        self.accept_any = accept_any
        self.no_cookie = no_cookie

    def __call__(self, url, method="GET", headers=None, timeout=20):
        headers = headers or {}
        path = url.split(".proxy.runpod.net", 1)[1]
        if path.startswith("/api/auth/login"):
            password = headers.get("X-Password")
            if self.accept_any or password == config.FILEBROWSER_TEST_PASSWORD:
                cookies = [] if self.no_cookie else [SESSION + "; Path=/; HttpOnly"]
                return 200, cookies
            return 401, []
        if path.startswith("/api/resources"):
            if self.open_listing or headers.get("Cookie") == SESSION:
                return 200, []
            return 401, []
        return 404, []


class FileBrowserCheck(unittest.TestCase):
    def run_check(self, fake):
        with mock.patch.object(comfyui, "_filebrowser_request", fake), \
             mock.patch.object(comfyui.time, "sleep"):
            return comfyui.check_filebrowser_requires_password("pod1")

    def test_the_image_s_behaviour_passes(self):
        ok, detail = self.run_check(FakeFileBrowser())
        self.assertTrue(ok, detail)
        self.assertIn("GET /api/resources, session: HTTP 200", detail)

    def test_a_listing_without_a_session_fails(self):
        ok, detail = self.run_check(FakeFileBrowser(open_listing=True))
        self.assertFalse(ok)
        self.assertIn("no session: HTTP 200", detail)

    def test_a_login_with_any_password_fails(self):
        ok, detail = self.run_check(FakeFileBrowser(accept_any=True))
        self.assertFalse(ok)
        self.assertIn("wrong password: HTTP 200", detail)

    def test_a_login_without_a_cookie_fails(self):
        ok, detail = self.run_check(FakeFileBrowser(no_cookie=True))
        self.assertFalse(ok)
        self.assertIn("no session cookie", detail)

    def test_filebrowser_down_fails(self):
        ok, detail = self.run_check(lambda *_args, **_kwargs: (502, []))
        self.assertFalse(ok)
        self.assertIn("HTTP 502", detail)

    def test_a_proxy_404_that_clears_is_retried(self):
        real = FakeFileBrowser()
        answers = iter([(404, [])])
        fake = mock.Mock(side_effect=lambda *a, **k: next(answers, None) or real(*a, **k))
        ok, detail = self.run_check(fake)
        self.assertTrue(ok, detail)
        self.assertEqual(fake.call_count, 6)

    def test_it_targets_the_filebrowser_port(self):
        fake = mock.Mock(wraps=FakeFileBrowser())
        self.run_check(fake)
        for call in fake.call_args_list:
            self.assertIn(f"pod1-{config.FILEBROWSER_PORT}.proxy.runpod.net", call.args[0])


class ComfyUIPasswordCheck(unittest.TestCase):
    """The sweep saw the public proxy answer 404 once on a pod whose auth
    proxy had just answered 401."""

    def run_check(self, statuses):
        """statuses: HTTP codes, or exceptions to raise, in call order."""
        answers = iter(statuses)

        def answer(*_args, **_kwargs):
            status = next(answers, 401)
            if isinstance(status, Exception):
                raise status
            return status, b""

        with mock.patch.object(comfyui, "_request", side_effect=answer), \
             mock.patch.object(comfyui, "_wrong_password_status", side_effect=answer), \
             mock.patch.object(comfyui.time, "sleep"):
            return comfyui.check_comfyui_refuses_anonymous("pod1")

    def test_all_401_passes(self):
        ok, detail = self.run_check([])
        self.assertTrue(ok, detail)
        self.assertIn("wrong password: HTTP 401", detail)

    def test_a_proxy_404_that_clears_is_retried(self):
        ok, detail = self.run_check([401, 404, 502])
        self.assertTrue(ok, detail)
        self.assertIn("GET /, no password: HTTP 401", detail)

    def test_a_404_that_stays_fails(self):
        ok, detail = self.run_check([401, 404, 404, 404])
        self.assertFalse(ok)
        self.assertIn("GET /, no password: HTTP 404 (expected 401)", detail)

    def test_a_dropped_connection_that_clears_is_retried(self):
        ok, detail = self.run_check([401, ConnectionResetError("reset"), TimeoutError("read")])
        self.assertTrue(ok, detail)

    def test_a_connection_error_that_stays_fails(self):
        ok, detail = self.run_check([ConnectionResetError("reset")] * 3)
        self.assertFalse(ok)
        self.assertIn("POST /prompt, no password: ConnectionResetError: reset", detail)

    def test_an_open_comfyui_fails_without_retry(self):
        ok, detail = self.run_check([200])
        self.assertFalse(ok)
        self.assertIn("POST /prompt, no password: HTTP 200 (expected 401)", detail)


class FileBrowserPortExposed(unittest.TestCase):
    """The GPU sweep sets test_comfyui with no test_ports; the proxy answers
    404 for a port the pod does not expose."""

    def test_test_comfyui_alone_exposes_filebrowser(self):
        create = mock.Mock(return_value=("p1", "", ""))
        with mock.patch.dict(config.GROUP_TEST_COMFYUI, {"sweep_comfyui": True}, clear=True), \
             mock.patch.dict(config.GROUP_TEST_PORTS, {}, clear=True), \
             mock.patch.object(runner, "create_pod", create):
            runner._create_pod_with_retries(
                "runpod/comfyui:test", "RTX 5090", "gpu1", False, "sweep_comfyui",
            )
        ports = create.call_args.kwargs["test_ports"]
        self.assertIn(config.COMFYUI_PORT, ports)
        self.assertIn(config.FILEBROWSER_PORT, ports)


if __name__ == "__main__":
    unittest.main()
