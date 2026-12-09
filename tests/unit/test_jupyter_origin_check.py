"""The `?token=` proxy probe cannot see Jupyter's origin allow list.

Jupyter skips its origin check for token-authenticated requests, so that
probe passes whether `allow_origin_pat` admits every origin or none. The
browser sends the token once and then uses the login cookie, which is
origin-checked. `run_jupyter_origin_check` follows that path (STO-1385).
"""

import io
import unittest
import urllib.error
from unittest import mock

from runpod_smoke import config
from runpod_smoke.checks import foreign_origins, run_jupyter_origin_check


POD = "abc123"
OWN = config.proxy_url(POD, 8888)
FOREIGN = foreign_origins(POD)
REFUSED = {o: 404 for o in FOREIGN}


class _Opener:
    """Answers by Origin: `codes` maps an Origin (None for the login) to a status.

    `stalls` maps an Origin to how many leading requests time out first.
    """

    def __init__(self, codes, stalls=None):
        self.codes = codes
        self.stalls = dict(stalls or {})
        self.requests = []

    def open(self, req, timeout=None):
        self.requests.append(req)
        origin = req.get_header("Origin")
        if self.stalls.get(origin):
            self.stalls[origin] -= 1
            raise TimeoutError("The read operation timed out")
        code = self.codes[origin]
        if code >= 400:
            raise urllib.error.HTTPError(req.full_url, code, "", {}, io.BytesIO(b""))
        resp = mock.MagicMock()
        resp.status = code
        resp.__enter__.return_value = resp
        return resp


def _run(codes, stalls=None):
    opener = _Opener(codes, stalls)
    with mock.patch("urllib.request.build_opener", return_value=opener), \
            mock.patch("time.sleep"):
        ok, log = run_jupyter_origin_check(POD)
    return ok, log, opener.requests


class JupyterOriginCheck(unittest.TestCase):
    def test_foreign_origins_include_the_proxy_attackers(self):
        """The ticket's attacker is another pod on the same proxy domain."""
        self.assertIn(config.proxy_url("zzzzzzzzzzzzzz", 8888), FOREIGN)
        self.assertIn(config.proxy_url(POD, 8188), FOREIGN)
        self.assertNotIn(OWN, FOREIGN)
        self.assertNotIn(config.proxy_url("zzzzzzzzzzzzzz", 8888),
                         foreign_origins("zzzzzzzzzzzzzz"))

    def test_own_origin_allowed_foreign_refused_passes(self):
        ok, log, _ = _run({None: 200, OWN: 200, **REFUSED})
        self.assertTrue(ok, log)

    def test_origin_requests_ride_the_cookie_not_the_token(self):
        """A token on the origin requests would skip the check under test."""
        _, _, reqs = _run({None: 200, OWN: 200, **REFUSED})
        self.assertIn("token=", reqs[0].full_url)
        self.assertEqual([r.get_header("Origin") for r in reqs[1:]],
                         [OWN, *FOREIGN])
        for r in reqs[1:]:
            self.assertNotIn("token", r.full_url)

    def test_any_accepted_foreign_origin_fails(self):
        """allow_origin=*, or a pattern loose enough to admit a sibling pod."""
        for accepted in FOREIGN:
            with self.subTest(origin=accepted):
                ok, log, _ = _run({None: 200, OWN: 200, **REFUSED, accepted: 200})
                self.assertFalse(ok)
                self.assertIn(f"Origin {accepted}: HTTP 200", log)
                self.assertIn("foreign origin is accepted", log)

    def test_foreign_origin_failing_for_another_reason_fails(self):
        """A proxy error is not Jupyter refusing the origin."""
        for code in (403, 500, 502, 503):
            with self.subTest(code=code):
                ok, log, _ = _run({None: 200, OWN: 200, **REFUSED, FOREIGN[0]: code})
                self.assertFalse(ok)
                self.assertIn(f"expected Jupyter's 404 refusal, got HTTP {code}", log)

    def test_own_origin_refused_fails(self):
        ok, log, _ = _run({None: 200, OWN: 404, **REFUSED})
        self.assertFalse(ok)
        self.assertIn("own proxy origin is refused", log)

    def test_failed_login_fails(self):
        ok, log, reqs = _run({None: 403})
        self.assertFalse(ok)
        self.assertEqual(len(reqs), 1)
        self.assertNotIn(config.JUPYTER_TEST_PASSWORD, log)

    def test_unreachable_proxy_fails(self):
        opener = mock.MagicMock()
        opener.open.side_effect = TimeoutError("timed out")
        with mock.patch("urllib.request.build_opener", return_value=opener), \
                mock.patch("time.sleep"):
            ok, log = run_jupyter_origin_check(POD)
        self.assertFalse(ok)
        self.assertIn("FAIL: TimeoutError", log)
        self.assertEqual(opener.open.call_count, 3)

    def test_proxy_stall_is_retried(self):
        """One slow proxy read is not an origin verdict (PR #207, L4 pod)."""
        ok, log, reqs = _run({None: 200, OWN: 200, **REFUSED}, stalls={OWN: 2})
        self.assertTrue(ok, log)
        self.assertEqual([r.get_header("Origin") for r in reqs[1:4]], [OWN] * 3)
        self.assertIn("attempt #2: TimeoutError", log)

    def test_stalled_login_is_retried(self):
        ok, log, _ = _run({None: 200, OWN: 200, **REFUSED}, stalls={None: 1})
        self.assertTrue(ok, log)

    def test_http_answer_is_not_retried(self):
        """A refusal is Jupyter's verdict; retrying could mask a flapping allow list."""
        ok, log, reqs = _run({None: 200, OWN: 404, **REFUSED})
        self.assertFalse(ok)
        self.assertEqual(len(reqs), 2)
        _, _, reqs = _run({None: 200, OWN: 200, **REFUSED, FOREIGN[0]: 200})
        self.assertEqual(len(reqs), 3)


if __name__ == "__main__":
    unittest.main()
