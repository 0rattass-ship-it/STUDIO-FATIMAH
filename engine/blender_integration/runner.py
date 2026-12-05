"""Run Blender in a bounded subprocess using private JSON request files."""

import json
import math
import os
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional, Set

from engine.core.config_loader import load_json
from engine.core.error_handler import ConfigurationError, PathValidationError
from engine.core.path_manager import PathManager, resolve_project_path
from engine.blender_integration.errors import (
    BlenderExecutionError,
    BlenderNotFoundError,
    BlenderPathError,
    BlenderResponseError,
    BlenderTimeoutError,
)

DEFAULT_BLENDER_EXECUTABLE = Path(
    r"C:\Program Files\Blender Foundation\Blender 5.1\blender.exe"
)
_SUPPORTED_OPERATIONS: Set[str] = {"ping", "probe", "init_scene", "import_asset"}


class BlenderRunner:
    """Validate inputs, invoke Blender without a shell, and read its response."""

    def __init__(
        self,
        blender_executable: Optional[Path] = None,
        studio_root: Optional[Path] = None,
        timeout_seconds: float = 120.0,
    ) -> None:
        try:
            discovered_root = PathManager.discover_root()
            requested_root = (
                discovered_root if studio_root is None else Path(studio_root)
            )
            self.studio_root = Path(
                resolve_project_path(requested_root, requested_root)
            )
        except (OSError, PathValidationError, TypeError, ValueError) as error:
            raise BlenderPathError(
                "Could not validate the studio root: {}".format(error)
            ) from error

        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be a finite positive number.")
        self.timeout_seconds = float(timeout_seconds)
        self.blender_executable = Path(
            DEFAULT_BLENDER_EXECUTABLE
            if blender_executable is None
            else blender_executable
        )
        self.worker_script = self.studio_root / "scripts" / "blender" / "worker.py"

    def run(self, operation: str, **parameters: Any) -> Dict[str, Any]:
        """Run one supported operation and return its decoded JSON response."""
        request = self._validated_request(operation, parameters)
        executable = self._validate_executable(operation)
        worker_script = self._validate_worker_script(operation)
        request_bytes = self._encode_json(request, operation)

        try:
            with tempfile.TemporaryDirectory(
                prefix=".blender-run-",
                dir=str(self.studio_root),
            ) as temporary_directory:
                temporary_root = Path(temporary_directory)
                request_path = temporary_root / "request.json"
                response_path = temporary_root / "response.json"
                self._write_exclusive(request_path, request_bytes, operation)
                command = [
                    str(executable),
                    "--background",
                    "--factory-startup",
                    "--python-exit-code",
                    "1",
                    "--python",
                    str(worker_script),
                    "--",
                    "--request",
                    str(request_path),
                    "--response",
                    str(response_path),
                ]
                environment = os.environ.copy()
                environment.update(
                    {
                        "BLENDER_USER_CONFIG": str(temporary_root / "user-config"),
                        "BLENDER_USER_SCRIPTS": str(temporary_root / "user-scripts"),
                        "BLENDER_USER_DATAFILES": str(
                            temporary_root / "user-datafiles"
                        ),
                        "BLENDER_USER_EXTENSIONS": str(
                            temporary_root / "user-extensions"
                        ),
                    }
                )
                try:
                    completed = subprocess.run(
                        command,
                        cwd=str(self.studio_root),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=self.timeout_seconds,
                        env=environment,
                        shell=False,
                    )
                except subprocess.TimeoutExpired as error:
                    raise BlenderTimeoutError(
                        operation,
                        self.timeout_seconds,
                    ) from error
                except OSError as error:
                    raise BlenderExecutionError(
                        operation,
                        "Could not start Blender: {}".format(error),
                    ) from error

                if completed.returncode != 0:
                    raise BlenderExecutionError(
                        operation,
                        "Blender operation {!r} failed with exit code {}: {}".format(
                            operation,
                            completed.returncode,
                            completed.stderr.strip() or completed.stdout.strip(),
                        ),
                        returncode=completed.returncode,
                        stdout=completed.stdout,
                        stderr=completed.stderr,
                    )
                if not response_path.is_file():
                    raise BlenderResponseError(
                        "Blender operation {!r} did not create a response file."
                        .format(operation)
                    )
                try:
                    return load_json(response_path, dict)
                except ConfigurationError as error:
                    raise BlenderResponseError(
                        "Blender returned invalid JSON for {!r}: {}".format(
                            operation, error
                        )
                    ) from error
        except BlenderExecutionError:
            raise
        except BlenderResponseError:
            raise
        except OSError as error:
            raise BlenderExecutionError(
                operation,
                "Could not create or clean Blender request files: {}".format(error),
            ) from error

    def _validated_request(
        self,
        operation: str,
        parameters: Dict[str, Any],
    ) -> Dict[str, Any]:
        if operation not in _SUPPORTED_OPERATIONS:
            raise ValueError("Unsupported Blender operation: {}".format(operation))

        if operation in ("ping", "probe"):
            if parameters:
                raise ValueError(
                    "{} does not accept parameters.".format(operation)
                )
            return {"operation": operation}

        if operation == "init_scene":
            if set(parameters) != {"scene_path"}:
                raise ValueError("init_scene requires only scene_path.")
            scene_path = self._resolve_studio_path(
                parameters["scene_path"],
                "scene",
            )
            if scene_path.suffix.lower() != ".blend":
                raise BlenderPathError("The scene output must have a .blend suffix.")
            if not scene_path.parent.is_dir():
                raise BlenderPathError(
                    "Scene output directory does not exist: {}".format(
                        scene_path.parent
                    )
                )
            self._require_new_file_target(scene_path)
            return {"operation": operation, "scene_path": str(scene_path)}

        if set(parameters) != {"scene_path", "asset_path"}:
            raise ValueError(
                "import_asset requires scene_path and asset_path."
            )
        scene_path = self._resolve_studio_path(
            parameters["scene_path"],
            "scene",
        )
        asset_path = self._resolve_studio_path(
            parameters["asset_path"],
            "asset",
        )
        if scene_path.suffix.lower() != ".blend":
            raise BlenderPathError(
                "The target scene must use the .blend extension: {}".format(scene_path)
            )
        if asset_path.suffix.lower() not in (".glb", ".blend"):
            raise BlenderPathError(
                "Only .glb and .blend assets can be imported: {}".format(asset_path)
            )
        self._require_existing_file(scene_path, "target scene")
        self._require_existing_file(asset_path, "asset")
        return {
            "operation": operation,
            "scene_path": str(scene_path),
            "asset_path": str(asset_path),
        }

    def _resolve_studio_path(self, value: Any, description: str) -> Path:
        if not isinstance(value, (str, Path)):
            raise BlenderPathError(
                "{} path must be a string or Path.".format(description.capitalize())
            )
        try:
            return resolve_project_path(self.studio_root, value)
        except (OSError, PathValidationError, TypeError, ValueError) as error:
            raise BlenderPathError(
                "{} path is outside the permitted studio tree: {}".format(
                    description.capitalize(), error
                )
            ) from error

    @staticmethod
    def _require_existing_file(path: Path, description: str) -> None:
        try:
            info = path.lstat()
        except OSError as error:
            raise BlenderPathError(
                "Could not inspect {} file {}: {}".format(description, path, error)
            ) from error
        if not stat.S_ISREG(info.st_mode):
            raise BlenderPathError(
                "{} is not a regular file: {}".format(description.capitalize(), path)
            )

    @staticmethod
    def _require_new_file_target(path: Path) -> None:
        parent = path.parent
        try:
            parent_info = parent.lstat()
            if not stat.S_ISDIR(parent_info.st_mode):
                raise BlenderPathError(
                    "Scene output parent is not a directory: {}".format(parent)
                )
            if (
                type(parent_info.st_dev) is not int
                or type(parent_info.st_ino) is not int
                or parent_info.st_dev < 0
                or parent_info.st_ino <= 0
            ):
                raise BlenderPathError(
                    "Could not reliably identify scene output directory: {}".format(
                        parent
                    )
                )
            parent_identity = (parent_info.st_dev, parent_info.st_ino)
            try:
                path.lstat()
            except FileNotFoundError:
                pass
            else:
                raise BlenderPathError(
                    "Refusing to overwrite an existing scene: {}".format(path)
                )
            current_parent_info = parent.lstat()
        except BlenderPathError:
            raise
        except OSError as error:
            raise BlenderPathError(
                "Could not verify the new scene path {}: {}".format(path, error)
            ) from error
        current_identity = (
            current_parent_info.st_dev,
            current_parent_info.st_ino,
        )
        if (
            not stat.S_ISDIR(current_parent_info.st_mode)
            or type(current_parent_info.st_dev) is not int
            or type(current_parent_info.st_ino) is not int
            or current_parent_info.st_dev < 0
            or current_parent_info.st_ino <= 0
            or parent_identity != current_identity
        ):
            raise BlenderPathError(
                "Scene output directory changed during validation: {}".format(parent)
            )

    def _validate_executable(self, operation: str) -> Path:
        try:
            executable = self.blender_executable.resolve(strict=True)
            if (
                executable.name.casefold() != "blender.exe"
                or not executable.is_file()
            ):
                raise OSError("the path is not a blender.exe regular file")
            return executable
        except (OSError, RuntimeError) as error:
            raise BlenderNotFoundError(
                "Blender executable is unavailable at {}: {}".format(
                    self.blender_executable, error
                )
            ) from error

    def _validate_worker_script(self, operation: str) -> Path:
        try:
            worker = resolve_project_path(self.studio_root, self.worker_script)
        except (OSError, PathValidationError, TypeError, ValueError) as error:
            raise BlenderExecutionError(
                operation,
                "Blender worker script is outside the studio tree: {}".format(
                    error
                ),
            ) from error
        if not worker.is_file():
            raise BlenderExecutionError(
                operation,
                "Blender worker script does not exist: {}".format(worker),
            )
        return worker

    @staticmethod
    def _encode_json(request: Dict[str, Any], operation: str) -> bytes:
        try:
            text = json.dumps(
                request,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
            return (text + "\n").encode("utf-8", errors="strict")
        except (TypeError, ValueError, UnicodeError) as error:
            raise BlenderResponseError(
                "Could not encode the {!r} request: {}".format(operation, error)
            ) from error

    @staticmethod
    def _write_exclusive(path: Path, data: bytes, operation: str) -> None:
        try:
            descriptor = os.open(
                str(path),
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                0o600,
            )
            with os.fdopen(descriptor, "wb") as request_file:
                request_file.write(data)
                request_file.flush()
                os.fsync(request_file.fileno())
        except OSError as error:
            raise BlenderExecutionError(
                operation,
                "Could not securely write the Blender request: {}".format(error),
            ) from error
