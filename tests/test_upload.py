import io
import os
import unittest
from unittest.mock import patch

import httpx
from PIL import Image

TOKEN = "test" * 8
HEADERS = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/octet-stream"}


class UploadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch.dict(os.environ, {"MCP_TOKEN": TOKEN, "ANEXO_HOSTS": ""}):
            from dtf_mcp import server

        self.server = server
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://local")
        self.addAsyncCleanup(self.client.aclose)

    async def test_upload_returns_measurements_and_image_without_allowed_hosts(self):
        image = io.BytesIO()
        Image.new("RGB", (56, 120)).save(image, format="PNG", dpi=(2.54, 2.54))
        result = await self.client.post("/measure", headers=HEADERS, content=image.getvalue())
        self.assertEqual(result.status_code, 200)
        data = result.json()
        page = data["structuredContent"]["paginas"][0]
        self.assertAlmostEqual(page["largura_m"], 0.56)
        self.assertEqual(data["content"][1]["mimeType"], "image/jpeg")

    async def test_upload_requires_bearer_token(self):
        result = await self.client.post("/measure", content=b"anexo")
        self.assertEqual(result.status_code, 401)

    async def test_streaming_upload_cannot_exceed_file_limit(self):
        async def chunks():
            yield b"a" * 10
            yield b"b" * 10

        with patch.object(self.server, "MAX_FILE_BYTES", 15):
            result = await self.client.post("/measure", headers=HEADERS, content=chunks())
        self.assertEqual(result.status_code, 413)
