"""Engine-specific exceptions and consistent error logging."""

import logging


class EngineError(Exception):
    """Base class for expected engine initialization errors."""


class ConfigurationError(EngineError):
    """Raised when a required configuration file is invalid or unavailable."""


class PathValidationError(EngineError):
    """Raised when a configured project path is invalid or unavailable."""


class LoggingError(EngineError):
    """Raised when the engine cannot initialize its file logger."""


class ErrorHandler:
    """Provides consistent logging for expected engine errors."""

    @staticmethod
    def log_error(error: EngineError, logger: logging.Logger) -> None:
        """Log an engine error without suppressing or replacing it."""
        traceback = error.__traceback__
        if traceback is None:
            logger.error("%s: %s", type(error).__name__, error)
        else:
            logger.error(
                "%s: %s",
                type(error).__name__,
                error,
                exc_info=(type(error), error, traceback),
            )
