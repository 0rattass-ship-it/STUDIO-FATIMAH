"""Application entry point for Core Engine v0.1."""

import logging
from pathlib import Path
from typing import Any, Dict, Optional

from engine.core.config_loader import load_json
from engine.core.error_handler import ConfigurationError, EngineError, ErrorHandler
from engine.core.logger import get_logger
from engine.core.path_manager import PathManager

STUDIO_NAME = "FATIMAH STUDIO 2.0"
ENGINE_VERSION = "0.1"


class Application:
    """Load the studio configuration and report engine readiness."""

    def __init__(self) -> None:
        self.status_message = "Core Engine v0.1 has not been initialized."
        self.logger: logging.Logger = logging.getLogger("fatimah_studio")
        self.root: Optional[Path] = None

    def run(self) -> bool:
        """Initialize paths, configuration, and logging without starting Blender."""
        active_logger: Optional[logging.Logger] = None
        try:
            self.root = PathManager.discover_root()
            paths_file = self.root / "config" / "settings" / "paths.json"
            path_config = load_json(paths_file, dict)
            path_manager = PathManager(path_config, root=self.root)
            path_manager.validate_paths()

            active_logger = get_logger(
                "fatimah_studio", log_directory=path_manager.logs_dir
            )
            self.logger = active_logger

            studio_file = path_manager.config_dir / "settings" / "studio.json"
            studio_config = load_json(studio_file, dict)
            studio_name = self._read_studio_name(studio_config)
        except EngineError as error:
            if active_logger is None and self.root is not None:
                active_logger = get_logger(
                    "fatimah_studio", log_directory=self.root / "logs"
                )
                self.logger = active_logger
            ErrorHandler.log_error(error, active_logger or self.logger)
            self.status_message = "Core Engine v0.1 initialization failed: {}".format(
                error
            )
            return False

        self.status_message = (
            "{} Core Engine v{} initialized successfully. "
            "Project paths validated; Blender was not started."
        ).format(studio_name, ENGINE_VERSION)
        active_logger.info(self.status_message)
        return True

    @staticmethod
    def _read_studio_name(studio_config: Dict[str, Any]) -> str:
        name = studio_config.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ConfigurationError(
                "Studio configuration must contain a non-empty string 'name'."
            )
        return name
