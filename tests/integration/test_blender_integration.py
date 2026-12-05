"""End-to-end tests that invoke the installed Blender executable."""

import hashlib
import json
import struct
import tempfile
import unittest
from pathlib import Path

from engine.blender_integration import BlenderBridge, BlenderRunner
from engine.blender_integration.runner import DEFAULT_BLENDER_EXECUTABLE

_PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _write_triangle_glb(path: Path) -> None:
    positions = struct.pack(
        "<9f",
        0.0,
        0.0,
        0.0,
        1.0,
        0.0,
        0.0,
        0.0,
        1.0,
        0.0,
    )
    indices = struct.pack("<3H", 0, 1, 2)
    binary_chunk = positions + indices
    gltf_document = {
        "asset": {"version": "2.0", "generator": "FATIMAH STUDIO tests"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0, "name": "IntegrationTriangle"}],
        "meshes": [
            {
                "name": "IntegrationTriangle",
                "primitives": [
                    {
                        "attributes": {"POSITION": 0},
                        "indices": 1,
                    }
                ],
            }
        ],
        "buffers": [{"byteLength": len(binary_chunk)}],
        "bufferViews": [
            {
                "buffer": 0,
                "byteOffset": 0,
                "byteLength": len(positions),
                "target": 34962,
            },
            {
                "buffer": 0,
                "byteOffset": len(positions),
                "byteLength": len(indices),
                "target": 34963,
            },
        ],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5126,
                "count": 3,
                "type": "VEC3",
                "min": [0.0, 0.0, 0.0],
                "max": [1.0, 1.0, 0.0],
            },
            {
                "bufferView": 1,
                "componentType": 5123,
                "count": 3,
                "type": "SCALAR",
            },
        ],
    }
    json_chunk = json.dumps(
        gltf_document,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    json_chunk += b" " * ((-len(json_chunk)) % 4)
    binary_chunk += b"\x00" * ((-len(binary_chunk)) % 4)
    total_length = 12 + 8 + len(json_chunk) + 8 + len(binary_chunk)
    glb = (
        struct.pack("<4sII", b"glTF", 2, total_length)
        + struct.pack("<I4s", len(json_chunk), b"JSON")
        + json_chunk
        + struct.pack("<I4s", len(binary_chunk), b"BIN\x00")
        + binary_chunk
    )
    path.write_bytes(glb)


@unittest.skipUnless(
    DEFAULT_BLENDER_EXECUTABLE.is_file(),
    "Blender 5.1 is not installed at the configured default path.",
)
class BlenderIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="blender-integration-test-",
            dir=str(_PROJECT_ROOT / "tests"),
        )
        self.directory = Path(self.temporary_directory.name)
        self.bridge = BlenderBridge(
            BlenderRunner(
                blender_executable=DEFAULT_BLENDER_EXECUTABLE,
                studio_root=_PROJECT_ROOT,
                timeout_seconds=120.0,
            )
        )

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_probe_reports_actual_blender_and_python_versions(self) -> None:
        result = self.bridge.probe()

        self.assertEqual(result.operation, "probe")
        self.assertTrue(result.data["blender_version"].startswith("5.1.1"))
        self.assertRegex(result.data["python_version"], r"^\d+\.\d+\.\d+")
        self.assertTrue(
            any(
                engine in ("BLENDER_EEVEE", "BLENDER_EEVEE_NEXT")
                for engine in result.data["render_engines"]
            )
        )

    def test_init_scene_creates_real_metric_eevee_blend_file(self) -> None:
        scene_path = self.directory / "new-scene.blend"

        result = self.bridge.init_scene(scene_path)
        probe = self.bridge.probe()

        self.assertEqual(Path(result.data["scene_path"]), scene_path)
        self.assertIn(result.data["render_engine"], probe.data["render_engines"])
        self.assertTrue(result.data["render_engine"].startswith("BLENDER_EEVEE"))
        self.assertEqual(result.data["unit_system"], "METRIC")
        self.assertEqual(result.data["length_unit"], "METERS")
        self.assertEqual(result.data["unit_scale"], 1.0)
        self.assertEqual(result.data["object_count"], 0)
        self.assertTrue(scene_path.is_file())
        self.assertGreater(scene_path.stat().st_size, 0)

    def test_import_glb_preserves_source_hash_and_reports_added_object(self) -> None:
        scene_path = self.directory / "import-target.blend"
        asset_path = self.directory / "triangle.glb"
        self.bridge.init_scene(scene_path)
        _write_triangle_glb(asset_path)
        original_hash = hashlib.sha256(asset_path.read_bytes()).hexdigest()

        result = self.bridge.import_asset(scene_path, asset_path)

        self.assertIn("IntegrationTriangle", result.data["imported_objects"])
        self.assertTrue(scene_path.is_file())
        self.assertEqual(
            hashlib.sha256(asset_path.read_bytes()).hexdigest(),
            original_hash,
        )


if __name__ == "__main__":
    unittest.main()
