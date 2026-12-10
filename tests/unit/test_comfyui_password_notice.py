"""HTTP contract for the page served while a service password is missing."""

import importlib.util
import unittest
from pathlib import Path

try:
    from aiohttp.test_utils import TestClient, TestServer
except ImportError:
    TestClient = None

SCRIPT = Path(__file__).resolve().parents[2] / "official-templates/comfyui/scripts/password_notice.py"


@unittest.skipIf(TestClient is None, "aiohttp is not installed")
class PasswordNotice(unittest.IsolatedAsyncioTestCase):
    async def test_service_pages_and_disabled_routes(self):
        spec = importlib.util.spec_from_file_location("password_notice", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        for service, variable, minimum in (("ComfyUI", "COMFYUI_PASSWORD", 1), ("FileBrowser", "FILEBROWSER_PASSWORD", 14)):
            with self.subTest(service=service):
                async with TestClient(TestServer(module.create_app(service, minimum))) as client:
                    for path in ("/", "/files/?token=private-test-value"):
                        response = await client.get(path, headers={"Accept": "text/html"})
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.content_type, "text/html")
                        self.assertEqual(response.headers["Cache-Control"], "no-store")
                        page = await response.text()
                        for text in (service, variable, "Edit Pod", "Environment Variables", "For your security", f"{minimum} character"):
                            self.assertIn(text, page)
                        self.assertNotIn("private-test-value", page)
                        self.assertNotIn("<form", page)
                    self.assertEqual((await client.get("/api/resources")).status, 404)
                    self.assertEqual((await client.post("/prompt")).status, 405)
