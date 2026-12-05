"""Project-root discovery and validation of configured project paths."""

import os
import stat
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Union

from engine.core.error_handler import PathValidationError

PathInput = Union[str, Path]


def is_within_root(root: Path, path: Path) -> bool:
    """Return whether path is equal to or below root, using OS path rules."""
    try:
        common = os.path.commonpath(
            (os.path.normcase(str(root)), os.path.normcase(str(path)))
        )
    except ValueError:
        return False
    return common == os.path.normcase(str(root))


def _is_reparse_point(path: Path) -> bool:
    try:
        details = path.lstat()
    except FileNotFoundError:
        return False
    except OSError as error:
        raise PathValidationError(
            "Could not inspect path component {}: {}".format(path, error)
        ) from error

    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    attributes = getattr(details, "st_file_attributes", 0)
    return path.is_symlink() or bool(attributes & reparse_flag)


def _reject_reparse_components(path: Path, boundary: Path) -> None:
    current = path
    while True:
        if _is_reparse_point(current):
            raise PathValidationError(
                "Path contains a symbolic link or reparse point: {}".format(current)
            )
        if current == boundary:
            return
        if not is_within_root(boundary, current) or current.parent == current:
            raise PathValidationError(
                "Path is outside the studio root: {}".format(path)
            )
        current = current.parent


def resolve_project_path(
    root: PathInput,
    path: PathInput,
    allowed_root: Optional[PathInput] = None,
) -> Path:
    """Resolve a path inside the project, rejecting traversal and reparse points."""
    project_root = Path(os.path.abspath(str(root)))
    canonical_root = Path(__file__).resolve().parents[2]
    if not is_within_root(canonical_root, project_root):
        raise PathValidationError(
            "Project root must be inside {}: {}".format(canonical_root, project_root)
        )
    _reject_reparse_components(project_root, canonical_root)

    target = Path(path)
    if not target.is_absolute():
        target = project_root / target
    target = Path(os.path.abspath(str(target)))
    if not is_within_root(project_root, target):
        raise PathValidationError(
            "Path resolves outside the studio root: {}".format(target)
        )
    _reject_reparse_components(target, project_root)

    resolved_root = project_root.resolve()
    resolved_target = target.resolve()
    if not is_within_root(canonical_root, resolved_root):
        raise PathValidationError(
            "Resolved project root is outside {}: {}".format(
                canonical_root, resolved_root
            )
        )
    if not is_within_root(resolved_root, resolved_target):
        raise PathValidationError(
            "Path resolves outside the studio root: {}".format(resolved_target)
        )

    if allowed_root is not None:
        allowed = Path(os.path.abspath(str(allowed_root)))
        if not is_within_root(project_root, allowed):
            raise PathValidationError(
                "Allowed path boundary is outside the studio root: {}".format(
                    allowed
                )
            )
        resolved_allowed = allowed.resolve()
        if not is_within_root(resolved_root, resolved_allowed) or not is_within_root(
            resolved_allowed, resolved_target
        ):
            raise PathValidationError(
                "Path resolves outside its allowed project directory: {}".format(
                    resolved_target
                )
            )
    return resolved_target


class PathManager:
    """Resolve and validate paths relative to the studio project root."""

    REQUIRED_PATHS = ("config", "asset_library", "projects", "output", "logs")

    def __init__(
        self,
        path_config: Mapping[str, Any],
        root: Optional[PathInput] = None,
    ) -> None:
        canonical_root = Path(__file__).resolve().parents[2]
        requested_root = (
            Path(os.path.abspath(str(root))) if root is not None else canonical_root
        )
        if not is_within_root(canonical_root, requested_root):
            raise PathValidationError(
                "Studio root must be inside {}: {}".format(
                    canonical_root, requested_root
                )
            )
        _reject_reparse_components(requested_root, canonical_root)
        self.root = requested_root.resolve()
        if not is_within_root(canonical_root, self.root):
            raise PathValidationError(
                "Resolved studio root is outside {}: {}".format(
                    canonical_root, self.root
                )
            )
        if not self.root.is_dir():
            raise PathValidationError(
                "Studio root is not a directory: {}".format(self.root)
            )
        self._paths = self._resolve_configured_paths(path_config)

    @staticmethod
    def discover_root(module_file: Optional[PathInput] = None) -> Path:
        """Find the studio root from the location of a file under engine/core."""
        root = Path(__file__).resolve().parents[2]
        source_file = Path(__file__) if module_file is None else Path(module_file)
        source_file = Path(os.path.abspath(str(source_file)))
        engine_core = root / "engine" / "core"
        if not is_within_root(engine_core, source_file):
            raise PathValidationError(
                "Core module path must be inside {}: {}".format(
                    engine_core, source_file
                )
            )
        _reject_reparse_components(source_file, root)
        resolved_file = source_file.resolve()
        if not is_within_root(engine_core, resolved_file):
            raise PathValidationError(
                "Resolved core module path is outside the project: {}".format(
                    resolved_file
                )
            )
        required_markers = (
            root / "engine" / "core",
            root / "config" / "settings",
        )
        missing = [marker for marker in required_markers if not marker.is_dir()]
        if missing:
            raise PathValidationError(
                "Studio root markers are missing under {}: {}".format(
                    root, ", ".join(str(marker) for marker in missing)
                )
            )
        return root

    def _resolve_configured_paths(
        self, path_config: Mapping[str, Any]
    ) -> Dict[str, Path]:
        missing = [key for key in self.REQUIRED_PATHS if key not in path_config]
        unexpected = [key for key in path_config if key not in self.REQUIRED_PATHS]
        if missing:
            raise PathValidationError(
                "Path configuration is missing required entries: {}".format(
                    ", ".join(missing)
                )
            )
        if unexpected:
            raise PathValidationError(
                "Path configuration contains unsupported entries: {}".format(
                    ", ".join(str(key) for key in unexpected)
                )
            )

        resolved: Dict[str, Path] = {}
        for key in self.REQUIRED_PATHS:
            configured_value = path_config[key]
            if not isinstance(configured_value, str) or not configured_value.strip():
                raise PathValidationError(
                    "Configured path '{}' must be a non-empty relative path.".format(
                        key
                    )
                )

            relative_path = Path(configured_value)
            if relative_path.is_absolute() or relative_path.drive:
                raise PathValidationError(
                    "Configured path '{}' must be relative to the studio root.".format(
                        key
                    )
                )

            resolved[key] = resolve_project_path(
                self.root,
                self.root / relative_path,
                allowed_root=self.root,
            )
        return resolved

    def validate_paths(self) -> None:
        """Require every configured path to exist as a directory."""
        for key in self.REQUIRED_PATHS:
            path = resolve_project_path(
                self.root,
                self._paths[key],
                allowed_root=self.root,
            )
            if not path.is_dir():
                raise PathValidationError(
                    "Configured '{}' directory does not exist: {}".format(key, path)
                )

    def get_path(self, name: str) -> Path:
        """Return a configured path by its required key."""
        try:
            return self._paths[name]
        except KeyError as error:
            raise PathValidationError(
                "Unknown configured path: {}".format(name)
            ) from error

    @property
    def config_dir(self) -> Path:
        return self.get_path("config")

    @property
    def asset_library_dir(self) -> Path:
        return self.get_path("asset_library")

    @property
    def projects_dir(self) -> Path:
        return self.get_path("projects")

    @property
    def output_dir(self) -> Path:
        return self.get_path("output")

    @property
    def logs_dir(self) -> Path:
        return self.get_path("logs")
