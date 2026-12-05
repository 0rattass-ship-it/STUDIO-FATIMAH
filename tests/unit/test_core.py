"""Unit tests for Core Engine v0.1."""

import logging
import tempfile
import unittest
from pathlib import Path
from typing import Dict

from engine.core.config_loader import load_json
from engine.core.error_handler import (
    ConfigurationError,
    ErrorHandler,
    PathValidationError,
)
from engine.core.path_manager import PathManager


class ConfigLoaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(
            prefix="core-config-", dir=str(Path(__file__).resolve().parent)
        )
        self.directory = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_loads_valid_utf8_json_with_expected_type(self) -> None:
        config_file = self.directory / "valid.json"
        config_file.write_text(
            '{"name": "FATIMAH STUDIO 2.0", "label": "استوديو"}',
            encoding="utf-8",
        )

        config = load_json(config_file, dict)

        self.assertEqual(config["name"], "FATIMAH STUDIO 2.0")
        self.assertEqual(config["label"], "استوديو")

    def test_rejects_invalid_json(self) -> None:
        config_file = self.directory / "invalid.json"
        config_file.write_text('{"name":', encoding="utf-8")

        with self.assertRaisesRegex(ConfigurationError, "Invalid JSON"):
            load_json(config_file, dict)

    def test_rejects_non_finite_json_numbers(self) -> None:
        for value in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(value=value):
                config_file = self.directory / "non-finite.json"
                config_file.write_text(
                    '{"value": %s}' % value,
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ConfigurationError, "Non-standard"):
                    load_json(config_file, dict)

    def test_reports_missing_file(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "does not exist"):
            load_json(self.directory / "missing.json", dict)

    def test_rejects_unexpected_top_level_type(self) -> None:
        config_file = self.directory / "wrong-type.json"
        config_file.write_text("[]", encoding="utf-8")

        with self.assertRaisesRegex(ConfigurationError, "must contain dict"):
            load_json(config_file, dict)


class PathManagerTests(unittest.TestCase):
    def test_discovers_root_from_engine_module_location(self) -> None:
        root = PathManager.discover_root()

        self.assertEqual(root, Path(__file__).resolve().parents[2])
        self.assertTrue((root / "engine" / "core").is_dir())
        self.assertTrue((root / "config" / "settings").is_dir())

    def test_resolves_and_validates_configured_paths(self) -> None:
        root = PathManager.discover_root()
        path_config = load_json(
            root / "config" / "settings" / "paths.json",
            dict,
        )
        manager = PathManager(path_config, root=root)

        manager.validate_paths()

        self.assertEqual(manager.config_dir, root / "config")
        self.assertEqual(manager.asset_library_dir, root / "asset_library")
        self.assertEqual(manager.projects_dir, root / "projects")
        self.assertEqual(manager.output_dir, root / "output")
        self.assertEqual(manager.logs_dir, root / "logs")

    def test_rejects_paths_that_escape_the_project_root(self) -> None:
        path_config: Dict[str, str] = {
            "config": "config",
            "asset_library": "asset_library",
            "projects": "projects",
            "output": "..\\outside",
            "logs": "logs",
        }

        with self.assertRaisesRegex(PathValidationError, "outside the studio root"):
            PathManager(path_config, root=Path(__file__).resolve().parents[2])

    def test_rejects_injected_root_outside_the_project_without_using_it(self) -> None:
        path_config = {
            "config": "config",
            "asset_library": "asset_library",
            "projects": "projects",
            "output": "output",
            "logs": "logs",
        }

        with self.assertRaisesRegex(PathValidationError, "must be inside"):
            PathManager(path_config, root=Path("Z:\\not-a-project"))


class LoggerTests(unittest.TestCase):
    def test_repeated_initialization_does_not_duplicate_file_handlers(self) -> None:
        root = PathManager.discover_root()
        with tempfile.TemporaryDirectory(
            prefix="core-logger-", dir=str(root / "logs")
        ) as temp_dir:
            logger_name = "fatimah_studio.tests.logger"
            logger = logging.getLogger(logger_name)
            for existing in list(logger.handlers):
                logger.removeHandler(existing)
                existing.close()

            first = None
            try:
                first = self._get_logger(logger_name, Path(temp_dir))
                second = self._get_logger(logger_name, Path(temp_dir))
                managed_handlers = [
                    handler
                    for handler in logger.handlers
                    if getattr(handler, "_fatimah_studio_file_handler", False)
                ]

                self.assertIs(first, second)
                self.assertEqual(len(managed_handlers), 1)
                first.info("logger initialization test")
                managed_handlers[0].flush()
                self.assertTrue((Path(temp_dir) / "core.log").is_file())
            finally:
                for handler in list(logger.handlers):
                    if getattr(handler, "_fatimah_studio_file_handler", False):
                        logger.removeHandler(handler)
                        handler.close()

    @staticmethod
    def _get_logger(name: str, log_directory: Path) -> logging.Logger:
        from engine.core.logger import get_logger

        return get_logger(name, log_directory)


class ErrorHandlerTests(unittest.TestCase):
    def test_logs_engine_errors_at_error_level(self) -> None:
        logger = logging.getLogger("fatimah_studio.tests.errors")

        with self.assertLogs(logger, level="ERROR") as captured:
            ErrorHandler.log_error(ConfigurationError("invalid test configuration"), logger)

        self.assertIn("ConfigurationError", captured.output[0])
        self.assertIn("invalid test configuration", captured.output[0])


if __name__ == "__main__":
    unittest.main()
