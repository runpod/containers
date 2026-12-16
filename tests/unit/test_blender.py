"""runpod/blender: the MCP endpoint's auth middleware and the Serverless job
input check, run against the real files. Both are standard library only."""

import asyncio
import base64
import importlib.util
import os
import socket
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "official-templates/blender/scripts"

TOKEN = "s3cret-token-value"


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Recorder:
    def __init__(self):
        self.calls = []

    async def __call__(self, scope, receive, send):
        self.calls.append(scope)
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})


def request(app, path, *, method="POST", auth=None, kind="http", root_path=""):
    headers = [(b"host", b"abc123-8000.proxy.runpod.net")]
    if auth is not None:
        headers.append((b"authorization", auth.encode("latin-1")))
    scope = {
        "type": kind,
        "method": method,
        "path": path,
        "root_path": root_path,
        "headers": headers,
    }
    events = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(event):
        events.append(event)

    asyncio.run(app(scope, receive, send))
    for event in events:
        if event["type"] == "http.response.start":
            return event["status"], events
        if event["type"] == "websocket.close":
            return event["code"], events
    return None, events


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class AuthMiddleware(unittest.TestCase):
    def setUp(self):
        self.module = load("runpod_blender_auth")
        self.inner = Recorder()
        # Stands in for the add-on's socket inside Blender.
        self.addon = socket.socket()
        self.addon.bind(("127.0.0.1", 0))
        self.addon.listen(8)
        self.addCleanup(self.addon.close)
        with mock.patch.dict(os.environ, {"BLENDER_MCP_TOKEN": TOKEN}, clear=True):
            self.app = self.module.BearerAuth(self.inner, addon_address=self.addon.getsockname())

    def assert_closed(self, path, **kw):
        before = len(self.inner.calls)
        status, _ = request(self.app, path, **kw)
        self.assertEqual(status, 401, f"{path} should need the token")
        self.assertEqual(len(self.inner.calls), before, f"{path} reached the MCP server")

    def test_refuses_to_load_without_a_token(self):
        short = "x" * (self.module.MIN_TOKEN_LENGTH - 1)
        for env in ({}, {"BLENDER_MCP_TOKEN": ""}, {"BLENDER_MCP_TOKEN": "   "},
                    {"BLENDER_MCP_TOKEN": short}, {"BLENDER_MCP_TOKEN": f"  {short}  "}):
            with mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaises(RuntimeError):
                    self.module.BearerAuth(Recorder())

    def test_minimum_length_token_is_accepted(self):
        token = "x" * self.module.MIN_TOKEN_LENGTH
        with mock.patch.dict(os.environ, {"BLENDER_MCP_TOKEN": token}, clear=True):
            app = self.module.BearerAuth(Recorder())
        self.assertEqual(request(app, "/mcp", auth=f"Bearer {token}")[0], 200)

    def test_start_sh_uses_the_same_minimum(self):
        start = (SCRIPTS / "start.sh").read_text()
        self.assertIn(f"MIN_TOKEN_LENGTH={self.module.MIN_TOKEN_LENGTH}\n", start)

    def test_mcp_needs_the_token(self):
        self.assert_closed("/mcp")
        self.assert_closed("/mcp", method="GET")
        self.assert_closed("/mcp", method="DELETE")
        self.assert_closed("/")
        self.assert_closed("/anything/else")

    def test_the_right_token_reaches_the_server(self):
        for auth in (f"Bearer {TOKEN}", f"bearer {TOKEN}", f"Bearer  {TOKEN} "):
            status, _ = request(self.app, "/mcp", auth=auth)
            self.assertEqual(status, 200, auth)
        self.assertEqual(len(self.inner.calls), 3)

    def test_wrong_or_malformed_credentials_are_refused(self):
        for auth in (
            "Bearer wrong",
            f"Bearer {TOKEN}x",
            f"Basic {TOKEN}",
            TOKEN,
            "Bearer ",
            "",
        ):
            self.assert_closed("/mcp", auth=auth)

    def test_health_is_answered_without_reaching_the_server(self):
        status, events = request(self.app, "/health", method="GET")
        self.assertEqual(status, 200)
        self.assertEqual(events[1]["body"], b'{"status": "ok"}')
        self.assertEqual(self.inner.calls, [])

    def test_health_is_503_while_blender_does_not_answer(self):
        with mock.patch.dict(os.environ, {"BLENDER_MCP_TOKEN": TOKEN}, clear=True):
            app = self.module.BearerAuth(self.inner, addon_address=("127.0.0.1", free_port()))
        status, events = request(app, "/health", method="GET")
        self.assertEqual(status, 503)
        self.assertIn(b'"starting"', events[1]["body"])
        self.assertEqual(self.inner.calls, [])

    def test_health_probes_the_mcp_servers_blender_address(self):
        env = {"BLENDER_MCP_TOKEN": TOKEN, "BLENDER_HOST": "10.0.0.5", "BLENDER_PORT": "9999"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(self.module.BearerAuth(Recorder()).addon_address, ("10.0.0.5", 9999))
        with mock.patch.dict(os.environ, {"BLENDER_MCP_TOKEN": TOKEN}, clear=True):
            self.assertEqual(self.module.BearerAuth(Recorder()).addon_address, ("localhost", 9876))

    def test_health_match_is_exact(self):
        for path in ("/health/", "/healthz", "/health/x", "//health"):
            self.assert_closed(path, method="GET")

    def test_root_path_is_stripped(self):
        status, _ = request(self.app, "/prefix/health", method="GET", root_path="/prefix")
        self.assertEqual(status, 200)
        self.assert_closed("/prefix/mcp", root_path="/prefix")

    def test_websocket_without_token_is_closed(self):
        status, _ = request(self.app, "/mcp", kind="websocket")
        self.assertEqual(status, 1008)
        self.assertEqual(self.inner.calls, [])

    def test_401_says_so_in_json(self):
        status, events = request(self.app, "/mcp")
        self.assertEqual(status, 401)
        start, body = events
        self.assertIn((b"www-authenticate", b"Bearer"), start["headers"])
        self.assertEqual(body["body"], b'{"error": "Unauthorized"}')

    def test_lifespan_passes_through(self):
        seen = []

        async def inner(scope, receive, send):
            seen.append(scope["type"])

        with mock.patch.dict(os.environ, {"BLENDER_MCP_TOKEN": TOKEN}, clear=True):
            app = self.module.BearerAuth(inner)
        asyncio.run(app({"type": "lifespan"}, None, None))
        self.assertEqual(seen, ["lifespan"])


class JobInput(unittest.TestCase):
    def setUp(self):
        self.job = load("runpod_blender_job")

    def assert_rejected(self, job_input, fragment):
        with self.assertRaises(self.job.JobInputError) as ctx:
            self.job.parse_job(job_input)
        self.assertIn(fragment, str(ctx.exception))

    def test_defaults(self):
        parsed = self.job.parse_job({"script": "import bpy"})
        self.assertEqual(parsed["engine"], "CYCLES")
        self.assertEqual(parsed["format"], "PNG")
        self.assertEqual(parsed["extension"], "png")
        self.assertIsNone(parsed["samples"])
        self.assertIsNone(parsed["resolution"])
        self.assertIsNone(parsed["frames"])

    def test_full_input(self):
        blend = base64.b64encode(b"BLENDER-v500").decode()
        parsed = self.job.parse_job({
            "script": "bpy.ops.mesh.primitive_monkey_add()",
            "blend_base64": blend,
            "engine": "BLENDER_EEVEE",
            "samples": 64,
            "resolution": [1280, 720],
            "frames": [1, 5, 10],
            "format": "JPEG",
        })
        self.assertEqual(parsed["blend_bytes"], b"BLENDER-v500")
        self.assertEqual(parsed["extension"], "jpg")
        self.assertEqual(parsed["resolution"], [1280, 720])
        self.assertEqual(parsed["frames"], [1, 5, 10])

    def test_needs_something_to_render(self):
        self.assert_rejected({}, "nothing to render")
        self.assert_rejected({"engine": "CYCLES"}, "nothing to render")

    def test_input_must_be_an_object(self):
        for value in (None, [], "script", 1):
            self.assert_rejected(value, "JSON object")

    def test_unknown_fields_are_refused(self):
        self.assert_rejected({"script": "x", "sampels": 4}, "unknown input fields: sampels")

    def test_blend_sources(self):
        self.assert_rejected(
            {"blend_url": "https://example.com/a.blend", "blend_base64": "QQ=="}, "not both"
        )
        for url in ("file:///etc/passwd", "ftp://example.com/a.blend", "https://", 5):
            self.assert_rejected({"blend_url": url}, "http(s) URL")
        self.assert_rejected({"blend_base64": "not base64!"}, "not valid base64")
        self.assert_rejected({"blend_base64": ""}, "empty")
        parsed = self.job.parse_job({"blend_url": "https://example.com/a.blend"})
        self.assertEqual(parsed["blend_url"], "https://example.com/a.blend")

    def test_blend_keeps_its_engine_unless_given(self):
        for source in ({"blend_url": "https://example.com/a.blend"}, {"blend_base64": "QQ=="}):
            self.assertIsNone(self.job.parse_job(source)["engine"])
            parsed = self.job.parse_job({**source, "engine": "CYCLES"})
            self.assertEqual(parsed["engine"], "CYCLES")

    def test_engine_and_format(self):
        self.assert_rejected({"blend_url": "https://example.com/a.blend", "engine": None},
                             "engine must be")
        self.assert_rejected({"script": "x", "engine": "WORKBENCH"}, "engine must be")
        self.assert_rejected({"script": "x", "format": "TIFF"}, "format must be")

    def test_numbers(self):
        self.assert_rejected({"script": "x", "samples": 0}, "samples must be between")
        self.assert_rejected({"script": "x", "samples": True}, "samples must be an integer")
        self.assert_rejected({"script": "x", "samples": "64"}, "samples must be an integer")
        self.assert_rejected({"script": "x", "resolution": [1920]}, "[width, height]")
        self.assert_rejected({"script": "x", "resolution": [1920, 0]}, "height must be between")
        self.assert_rejected({"script": "x", "resolution": [99999, 10]}, "width must be between")

    def test_frames(self):
        self.assert_rejected({"script": "x", "frames": []}, "non-empty list")
        self.assert_rejected({"script": "x", "frames": 3}, "non-empty list")
        self.assert_rejected({"script": "x", "frames": [1, 1]}, "must not repeat")
        self.assert_rejected({"script": "x", "frames": [1.5]}, "frame must be an integer")
        too_many = list(range(self.job.MAX_FRAMES + 1))
        self.assert_rejected({"script": "x", "frames": too_many}, "at most")

    def test_empty_script_is_refused(self):
        self.assert_rejected({"script": "  "}, "non-empty string")


if __name__ == "__main__":
    sys.exit(unittest.main())
