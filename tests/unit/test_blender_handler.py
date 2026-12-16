"""runpod/blender Serverless handler, run for real against a stub `blender`
that writes frames and a manifest the way render_job.py does.

Covers what the GPU smoke test does not reach: frames uploaded to a bucket,
a .blend downloaded from blend_url, and the BLENDER_MAX_BLEND_MB and
BLENDER_JOB_TIMEOUT limits. The runpod SDK is replaced by stubs, so this runs
without it.
"""

import base64
import functools
import http.server
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "official-templates/blender/scripts"

# Stands in for `blender -b [scene.blend] ... --python render_job.py -- job.json`:
# records its arguments and the .blend it was given, then writes one file per
# frame and the manifest. FAKE_BLENDER_SLEEP / FAKE_BLENDER_FAIL change how it ends.
FAKE_BLENDER = """#!{python}
import json, os, shutil, sys, time
args = sys.argv[1:]
record = os.environ["FAKE_BLENDER_RECORD"]
with open(record + "/argv.json", "w") as f:
    json.dump(args, f)
if len(args) > 1 and args[1].endswith(".blend"):
    shutil.copy(args[1], record + "/scene.blend")
time.sleep(float(os.environ.get("FAKE_BLENDER_SLEEP", "0")))
if os.environ.get("FAKE_BLENDER_FAIL"):
    print("Error: Python: Traceback ... NameError")
    sys.exit(1)
job = json.load(open(args[args.index("--") + 1]))
frames = job["frames"] or [1]
files = []
for frame in frames:
    name = "frame_%04d.%s" % (frame, job["extension"])
    with open(os.path.join(job["output_dir"], name), "wb") as f:
        f.write(b"frame %d" % frame)
    files.append({{"frame": frame, "filename": name}})
manifest = {{"files": files, "engine": job["engine"] or "CYCLES", "device": "OPTIX",
            "render_seconds": 0.1}}
with open(os.path.join(job["output_dir"], "manifest.json"), "w") as f:
    json.dump(manifest, f)
"""

BUCKET_ENV = {
    "BUCKET_ENDPOINT_URL": "https://bucket.example.com/renders",
    "BUCKET_ACCESS_KEY_ID": "key-id",
    "BUCKET_SECRET_ACCESS_KEY": "secret",
}


def load_handler():
    """Import handler.py with the runpod SDK replaced by stubs."""
    rp_upload = types.SimpleNamespace(upload_image=mock.Mock())
    runpod = types.ModuleType("runpod")
    runpod.serverless = types.ModuleType("runpod.serverless")
    runpod.serverless.utils = types.ModuleType("runpod.serverless.utils")
    runpod.serverless.utils.rp_upload = rp_upload
    stubs = {
        "runpod": runpod,
        "runpod.serverless": runpod.serverless,
        "runpod.serverless.utils": runpod.serverless.utils,
    }
    with mock.patch.dict(sys.modules, stubs), mock.patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
        spec = importlib.util.spec_from_file_location("blender_handler", SCRIPTS / "handler.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module, rp_upload


class QuietFiles(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass


class Handler(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.record = self.tmp / "record"
        self.record.mkdir()
        blender = self.tmp / "blender"
        blender.write_text(FAKE_BLENDER.format(python=sys.executable))
        blender.chmod(0o755)

        self.handler, self.rp_upload = load_handler()
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(self.handler, "BLENDER", str(blender)).start()
        env = {k: v for k, v in os.environ.items() if not k.startswith("BUCKET_")}
        env["FAKE_BLENDER_RECORD"] = str(self.record)
        mock.patch.dict(os.environ, env, clear=True).start()

    def run_job(self, job_input):
        return self.handler.handler({"id": "job-1", "input": job_input})

    def serve(self, body: bytes) -> str:
        """Serve body at a local http URL for blend_url."""
        root = self.tmp / "www"
        root.mkdir(exist_ok=True)
        (root / "scene.blend").write_bytes(body)
        handler = functools.partial(QuietFiles, directory=str(root))
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}/scene.blend"

    def test_frames_come_back_base64_without_a_bucket(self):
        result = self.run_job({"script": "import bpy", "frames": [1, 2]})
        self.assertNotIn("error", result)
        self.assertEqual([i["type"] for i in result["images"]], ["base64", "base64"])
        self.assertEqual(base64.b64decode(result["images"][1]["data"]), b"frame 2")
        self.assertEqual((result["engine"], result["device"]), ("CYCLES", "OPTIX"))
        self.rp_upload.upload_image.assert_not_called()

    def test_frames_go_to_the_bucket_when_it_is_configured(self):
        self.rp_upload.upload_image.side_effect = lambda job_id, path: f"https://signed/{Path(path).name}"
        with mock.patch.dict(os.environ, BUCKET_ENV):
            result = self.run_job({"script": "import bpy", "frames": [1, 2]})
        self.assertNotIn("error", result)
        self.assertEqual(
            [(i["type"], i["data"]) for i in result["images"]],
            [("url", "https://signed/frame_0001.png"), ("url", "https://signed/frame_0002.png")],
        )
        self.assertEqual([c.args[0] for c in self.rp_upload.upload_image.call_args_list], ["job-1", "job-1"])

    def test_a_partly_configured_bucket_is_not_used(self):
        for missing in BUCKET_ENV:
            env = {k: v for k, v in BUCKET_ENV.items() if k != missing}
            with mock.patch.dict(os.environ, env):
                result = self.run_job({"script": "import bpy"})
            self.assertEqual(result["images"][0]["type"], "base64", missing)
        self.rp_upload.upload_image.assert_not_called()

    def test_blend_url_is_downloaded_and_opened(self):
        url = self.serve(b"BLENDER-v503 scene")
        result = self.run_job({"blend_url": url})
        self.assertNotIn("error", result)
        argv = json.loads((self.record / "argv.json").read_text())
        self.assertEqual(argv[0], "-b")
        self.assertTrue(argv[1].endswith("scene.blend"))
        self.assertEqual((self.record / "scene.blend").read_bytes(), b"BLENDER-v503 scene")

    def test_blend_url_over_the_size_limit_is_refused(self):
        url = self.serve(b"x" * 100)
        with mock.patch.object(self.handler, "MAX_BLEND_BYTES", 10):
            result = self.run_job({"blend_url": url})
        self.assertIn("BLENDER_MAX_BLEND_MB", result["error"])
        self.assertFalse((self.record / "argv.json").exists(), "Blender ran anyway")

    def test_unreachable_blend_url_is_an_error(self):
        url = self.serve(b"x")
        result = self.run_job({"blend_url": url.replace("scene.blend", "missing.blend")})
        self.assertIn("could not download blend_url", result["error"])

    def test_a_render_over_the_time_limit_is_stopped(self):
        with mock.patch.object(self.handler, "JOB_TIMEOUT", 1), \
                mock.patch.dict(os.environ, {"FAKE_BLENDER_SLEEP": "5"}):
            result = self.run_job({"script": "import bpy"})
        self.assertIn("BLENDER_JOB_TIMEOUT", result["error"])

    def test_a_failed_render_returns_blenders_log(self):
        with mock.patch.dict(os.environ, {"FAKE_BLENDER_FAIL": "1"}):
            result = self.run_job({"script": "import bpy"})
        self.assertEqual(result["error"], "Blender exited with code 1")
        self.assertIn("NameError", result["log"])

    def test_the_job_dir_is_removed_afterwards(self):
        before = set(Path(tempfile.gettempdir()).glob("blender-job-*"))
        self.run_job({"script": "import bpy"})
        self.assertEqual(set(Path(tempfile.gettempdir()).glob("blender-job-*")), before)


if __name__ == "__main__":
    unittest.main()
