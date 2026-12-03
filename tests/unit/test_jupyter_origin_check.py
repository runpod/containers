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
    """Answers by Origin: `codes` maps an Origin (None for the login) to a status."""

    def __init__(self, codes):
        self.codes = codes
        self.requests = []

    def open(self, req, timeout=None):
        self.requests.append(req)
        code = self.codes[req.get_header("Origin")]
        if code >= 400:
            raise urllib.error.HTTPError(req.full_url, code, "", {}, io.BytesIO(b""))
        resp = mock.MagicMock()
        resp.status = code
        resp.__enter__.return_value = resp
        return resp


def _run(codes):
    opener = _Opener(codes)
    with mock.patch("urllib.request.build_opener", return_value=opener):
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
        with mock.patch("urllib.request.build_opener", return_value=opener):
            ok, log = run_jupyter_origin_check(POD)
        self.assertFalse(ok)
        self.assertIn("TimeoutError", log)


if __name__ == "__main__":
    unittest.main()
