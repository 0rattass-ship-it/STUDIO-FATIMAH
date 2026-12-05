"""Errors raised by the Blender subprocess integration."""


class BlenderIntegrationError(RuntimeError):
    """Base error for Blender integration failures."""


class BlenderNotFoundError(BlenderIntegrationError):
    """Raised when a usable Blender executable cannot be found."""


class BlenderPathError(BlenderIntegrationError):
    """Raised when an input path is invalid or outside the studio root."""


class BlenderExecutionError(BlenderIntegrationError):
    """Raised when Blender or a requested Blender operation fails."""

    def __init__(
        self,
        operation: str,
        message: str,
        returncode: int = None,
        stdout: str = "",
        stderr: str = "",
    ) -> None:
        self.operation = operation
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        super().__init__(message)


class BlenderTimeoutError(BlenderExecutionError):
    """Raised when Blender exceeds the configured execution timeout."""

    def __init__(self, operation: str, timeout_seconds: float) -> None:
        self.timeout_seconds = timeout_seconds
        super().__init__(
            operation,
            "Blender operation {!r} exceeded {:.3f} seconds.".format(
                operation, timeout_seconds
            ),
        )


class BlenderResponseError(BlenderIntegrationError):
    """Raised when Blender returns a missing, invalid, or malformed response."""
