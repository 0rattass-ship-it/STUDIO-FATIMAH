"""File-based logging for the studio engine."""

import logging
import os
from pathlib import Path
from typing import Optional

from engine.core.error_handler import LoggingError, PathValidationError
from engine.core.path_manager import PathManager

_HANDLER_MARKER = "_fatimah_studio_file_handler"
_HANDLER_PATH = "_fatimah_studio_log_path"


def get_logger(
    name: str = "fatimah_studio",
    log_directory: Optional[Path] = None,
) -> logging.Logger:
    """Return a logger with one managed UTF-8 file handler in the project's logs."""
    root = PathManager.discover_root()
    logs_root = (root / "logs").resolve()
    directory = Path(log_directory) if log_directory is not None else logs_root
    if not directory.is_absolute():
        directory = root / directory
    directory = directory.resolve()

    try:
        common = Path(os.path.commonpath((str(logs_root), str(directory))))
    except ValueError as error:
        raise PathValidationError(
            "Log directory must be inside the project logs directory."
        ) from error
    if common != logs_root:
        raise PathValidationError(
            "Log directory must be inside the project logs directory: {}".format(
                directory
            )
        )

    log_file = directory / "core.log"
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.propagate = False

    for handler in logger.handlers:
        if (
            getattr(handler, _HANDLER_MARKER, False)
            and getattr(handler, _HANDLER_PATH, None) == str(log_file)
        ):
            return logger

    try:
        directory.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(str(log_file), encoding="utf-8")
    except OSError as error:
        raise LoggingError(
            "Could not create engine log file {}: {}".format(log_file, error)
        ) from error

    handler.setLevel(logging.INFO)
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    setattr(handler, _HANDLER_MARKER, True)
    setattr(handler, _HANDLER_PATH, str(log_file))

    for existing in list(logger.handlers):
        if getattr(existing, _HANDLER_MARKER, False):
            logger.removeHandler(existing)
            existing.close()
    logger.addHandler(handler)
    return logger
