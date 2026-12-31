"""Isolated route tests. No Talk-ch database or application startup is needed."""
import unittest
import io
import json
import struct
import hashlib
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from PIL import Image

import flight_simulator


class FlightPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1]
        app = FastAPI()
        app.mount("/static", StaticFiles(directory=root / "static"), name="static")
        app.include_router(flight_simulator.router)
        cls.client = TestClient(app)

    def test_page_references_local_assets(self):
        response = self.client.get("/flight-simulator")
        self.assertEqual(response.status_code, 200)
        for asset in ("flight.js", "flight.css", "f22_raptor.glb", "f22_raptor_1k.glb", "f22_raptor_512.glb"):
            self.assertIn("/static/flight-simulator/" + asset, response.text)

    def test_built_assets_exist(self):
        root = Path(__file__).resolve().parents[1] / "static" / "flight-simulator"
        for name in ("flight.js", "flight.css", "f22_raptor.glb"):
            with self.subTest(name=name):
                self.assertTrue((root / name).is_file())
                self.assertGreater((root / name).stat().st_size, 0)

    def test_model_header(self):
        root = Path(__file__).resolve().parents[1] / "static" / "flight-simulator"
        with (root / "f22_raptor.glb").open("rb") as model:
            self.assertEqual(model.read(4), b"glTF")

    def test_quality_assets(self):
        root = Path(__file__).resolve().parents[1] / "static" / "flight-simulator"

        def read_glb(path):
            with path.open("rb") as f:
                magic, version, length = struct.unpack("<4sII", f.read(12))
                self.assertEqual((magic, version, length), (b"glTF", 2, path.stat().st_size))
                size, kind = struct.unpack("<II", f.read(8))
                self.assertEqual(kind, 0x4E4F534A)
                doc = json.loads(f.read(size))
                size, kind = struct.unpack("<II", f.read(8))
                self.assertEqual(kind, 0x004E4942)
                return doc, f.read(size)

        one, one_data = read_glb(root / "f22_raptor_1k.glb")
        small, small_data = read_glb(root / "f22_raptor_512.glb")
        for key in ("nodes", "meshes", "accessors", "animations", "materials", "textures"):
            self.assertEqual(one.get(key), small.get(key), key)
        self.assertEqual(len(one["bufferViews"]), len(small["bufferViews"]))
        image_views = {im["bufferView"] for im in one["images"]}
        for i, (a, b) in enumerate(zip(one["bufferViews"], small["bufferViews"])):
            if i in image_views:
                continue
            def view_bytes(view, data):
                offset = view.get("byteOffset", 0)
                return data[offset:offset + view["byteLength"]]
            self.assertEqual(view_bytes(a, one_data), view_bytes(b, small_data))
        for doc, data, max_size in ((one, one_data, 1024), (small, small_data, 512)):
            for im in doc["images"]:
                view = doc["bufferViews"][im["bufferView"]]
                offset = view.get("byteOffset", 0)
                with Image.open(io.BytesIO(data[offset:offset + view["byteLength"]])) as image:
                    self.assertLessEqual(max(image.size), max_size)
        digest = hashlib.sha256()
        with (root / "f22_raptor.glb").open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
        self.assertEqual(digest.hexdigest(), "7e2e7b06d4ef474cee47ad6d92f7f8bd0e6375ba0b265a5f95d08842a1050ed5")


if __name__ == "__main__":
    unittest.main()
