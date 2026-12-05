"""Unit tests for safe Blender process execution and response validation."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from engine.blender_integration import (
    BlenderBridge,
    BlenderExecutionError,
    BlenderNotFoundError,
    BlenderPathError,
    BlenderResponseError,
    BlenderRunner,
    BlenderTimeoutError,
)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]


class BlenderRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="blender-unit-test-",
            dir=str(_PROJECT_ROOT / "tests"),
        )
        self.directory = Path(self.temporary_directory.name)
        self.fake_executable = self.directory / "blender.exe"
        self.fake_executable.write_bytes(b"test executable placeholder")
        self.runner = BlenderRunner(
            blender_executable=self.fake_executable,
            studio_root=_PROJECT_ROOT,
            timeout_seconds=2.0,
        )

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def _respond_with(self, response):
        temporary_roots = []

        def fake_run(command, **kwargs):
            request_path = Path(command[command.index("--request") + 1])
            response_path = Path(command[command.index("--response") + 1])
            temporary_roots.append(response_path.parent)
            self.assertEqual(
                json.loads(request_path.read_text(encoding="utf-8"))["operation"],
                "probe",
            )
            self.assertIn("--background", command)
            self.assertIn("--factory-startup", command)
            self.assertIn("--python-exit-code", command)
            self.assertFalse(kwargs["shell"])
            response_path.write_text(
                json.dumps(response),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(command, 0, "ok", "")

        return fake_run, temporary_roots

    def test_rejects_missing_blender_executable(self) -> None:
        runner = BlenderRunner(
            blender_executable=self.directory / "missing-blender.exe",
            studio_root=_PROJECT_ROOT,
        )
        with mock.patch(
            "engine.blender_integration.runner.subprocess.run"
        ) as process:
            with self.assertRaises(BlenderNotFoundError):
                runner.run("probe")
        process.assert_not_called()

    def test_runs_probe_and_cleans_private_request_directory(self) -> None:
        expected = {
            "ok": True,
            "operation": "probe",
            "result": {
                "blender_version": "5.1.1",
                "python_version": "3.13.9",
                "render_engines": ["BLENDER_EEVEE"],
            },
        }
        fake_run, temporary_roots = self._respond_with(expected)

        with mock.patch(
            "engine.blender_integration.runner.subprocess.run",
            side_effect=fake_run,
        ):
            response = self.runner.run("probe")

        self.assertEqual(response, expected)
        self.assertEqual(len(temporary_roots), 1)
        self.assertFalse(temporary_roots[0].exists())

    def test_rejects_scene_paths_outside_the_studio_root(self) -> None:
        outside_scene = _PROJECT_ROOT.parent / "outside-scene.blend"
        with mock.patch(
            "engine.blender_integration.runner.subprocess.run"
        ) as process:
            with self.assertRaises(BlenderPathError):
                self.runner.run("init_scene", scene_path=outside_scene)
        process.assert_not_called()

    def test_rejects_assets_outside_the_studio_root(self) -> None:
        scene_path = self.directory / "target.blend"
        scene_path.write_bytes(b"test scene")
        outside_asset = _PROJECT_ROOT.parent / "outside-asset.glb"
        with mock.patch(
            "engine.blender_integration.runner.subprocess.run"
        ) as process:
            with self.assertRaises(BlenderPathError):
                self.runner.run(
                    "import_asset",
                    scene_path=scene_path,
                    asset_path=outside_asset,
                )
        process.assert_not_called()

    def test_reports_blender_execution_failure(self) -> None:
        def fail_process(command, **kwargs):
            return subprocess.CompletedProcess(
                command,
                7,
                "stdout details",
                "stderr details",
            )

        with mock.patch(
            "engine.blender_integration.runner.subprocess.run",
            side_effect=fail_process,
        ):
            with self.assertRaises(BlenderExecutionError) as raised:
                self.runner.run("probe")
        self.assertEqual(raised.exception.returncode, 7)
        self.assertEqual(raised.exception.stderr, "stderr details")

    def test_reports_timeout_and_cleans_private_request_directory(self) -> None:
        temporary_roots = []

        def timeout_process(command, **kwargs):
            response_path = Path(command[command.index("--response") + 1])
            temporary_roots.append(response_path.parent)
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        with mock.patch(
            "engine.blender_integration.runner.subprocess.run",
            side_effect=timeout_process,
        ):
            with self.assertRaises(BlenderTimeoutError):
                self.runner.run("probe")

        self.assertEqual(len(temporary_roots), 1)
        self.assertFalse(temporary_roots[0].exists())

    def test_reports_malformed_response_and_cleans_private_files(self) -> None:
        temporary_roots = []

        def write_invalid_json(command, **kwargs):
            response_path = Path(command[command.index("--response") + 1])
            temporary_roots.append(response_path.parent)
            response_path.write_text("{invalid", encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, "", "")

        with mock.patch(
            "engine.blender_integration.runner.subprocess.run",
            side_effect=write_invalid_json,
        ):
            with self.assertRaises(BlenderResponseError):
                self.runner.run("probe")
        self.assertEqual(len(temporary_roots), 1)
        self.assertFalse(temporary_roots[0].exists())

    def test_bridge_rejects_schema_invalid_probe_response(self) -> None:
        runner = mock.Mock()
        runner.run.return_value = {
            "ok": True,
            "operation": "probe",
            "result": {
                "blender_version": "5.1.1",
                "python_version": "3.13.7",
                "render_engines": ["BLENDER_EEVEE_NEXT", 3],
            },
        }
        bridge = BlenderBridge(runner=runner)

        with self.assertRaises(BlenderResponseError):
            bridge.probe()


if __name__ == "__main__":
    unittest.main()
