"""Standard-library validation for project manifests and local overrides."""

from pathlib import Path, PureWindowsPath
from typing import Any, Dict, Mapping, Optional

from engine.core.config_loader import load_json
from engine.core.error_handler import ConfigurationError
from engine.core.schema_validator import JSONSchemaValidator, SchemaValidationError
from engine.project_manager.models import Project

_WINDOWS_INVALID_FILENAME_CHARS = set('<>:"/\\|?*')
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    "CONIN$",
    "CONOUT$",
}.union({"COM{}".format(index) for index in range(1, 10)}).union(
    {"LPT{}".format(index) for index in range(1, 10)}
).union(
    {"COM{}".format(number) for number in ("¹", "²", "³")}
).union(
    {"LPT{}".format(number) for number in ("¹", "²", "³")}
)


class ProjectValidationError(ValueError):
    """Raised when a project manifest or referenced path is invalid."""


class ProjectValidator:
    """Validate the supported JSON Schema subset and project-specific rules."""

    def __init__(self, schema_path: Path) -> None:
        try:
            schema = load_json(schema_path, dict)
        except ConfigurationError as error:
            raise ProjectValidationError(
                "Could not load project schema {}: {}".format(schema_path, error)
            ) from error
        try:
            schema_validator = JSONSchemaValidator(schema)
        except SchemaValidationError as error:
            raise ProjectValidationError(str(error)) from error
        if schema.get("type") != "object":
            raise ProjectValidationError(
                "Project schema root must have type 'object'."
            )
        self.schema = schema
        self._schema_validator = schema_validator

    def validate(self, data: Mapping[str, Any]) -> Project:
        """Validate one complete project record and return a typed snapshot."""
        if not isinstance(data, Mapping):
            raise ProjectValidationError("Project manifest must be a JSON object.")
        normalized_data = dict(data)
        try:
            self._schema_validator.validate(normalized_data, "project")
        except SchemaValidationError as error:
            raise ProjectValidationError(str(error)) from error
        self._validate_project_relations(normalized_data)
        return Project.from_dict(normalized_data)

    def validate_override_record(self, data: Mapping[str, Any]) -> None:
        """Validate one override using its item schema and path/name invariants."""
        schema = self.schema["properties"]["local_overrides"]["items"]
        try:
            self._schema_validator.validate_value(data, schema, "local_override")
        except SchemaValidationError as error:
            raise ProjectValidationError(str(error)) from error
        self.validate_original_filename(data["original_filename"])

        expected_file_path = "local_overrides/{}/{}".format(
            data["override_id"], data["original_filename"]
        )
        if data["file_path"] != expected_file_path:
            raise ProjectValidationError(
                "Override file_path must remain inside its override_id directory."
            )

        source_path = data.get("source_path")
        if source_path is not None:
            if not isinstance(source_path, str) or "\\" in source_path:
                raise ProjectValidationError(
                    "Override source_path must be a safe project-relative path."
                )
            windows_path = PureWindowsPath(source_path)
            parts = source_path.split("/")
            if (
                windows_path.is_absolute()
                or windows_path.drive
                or not source_path.startswith("asset_library/")
                or source_path.endswith("/")
                or any(part in ("", ".", "..") for part in parts)
            ):
                raise ProjectValidationError(
                    "Override source_path must remain inside asset_library."
                )

    @staticmethod
    def validate_original_filename(filename: str) -> None:
        """Reject path components, traversal, and names invalid on Windows."""
        if (
            not isinstance(filename, str)
            or not filename
            or filename in (".", "..")
            or "/" in filename
            or "\\" in filename
            or any(ord(character) < 32 for character in filename)
            or any(character in _WINDOWS_INVALID_FILENAME_CHARS for character in filename)
            or filename.endswith((" ", "."))
        ):
            raise ProjectValidationError(
                "original_filename must be one valid Windows filename."
            )

        windows_path = PureWindowsPath(filename)
        if (
            windows_path.name != filename
            or windows_path.drive
            or windows_path.is_absolute()
            or filename.split(".", 1)[0].rstrip(" .").upper()
            in _WINDOWS_RESERVED_NAMES
        ):
            raise ProjectValidationError(
                "original_filename must not be a path or reserved Windows name."
            )

    def _validate_project_relations(self, data: Mapping[str, Any]) -> None:
        asset_versions: Dict[str, str] = {}
        for item in data["assets"]:
            asset_id = item["asset_id"]
            if asset_id in asset_versions:
                raise ProjectValidationError(
                    "Project contains duplicate asset_id: {}".format(asset_id)
                )
            asset_versions[asset_id] = item["version"]

        override_ids = set()
        for item in data["local_overrides"]:
            self.validate_override_record(item)
            override_id = item["override_id"]
            if override_id in override_ids:
                raise ProjectValidationError(
                    "Project contains duplicate override_id: {}".format(override_id)
                )
            override_ids.add(override_id)
            pinned_version = asset_versions.get(item["source_asset_id"])
            if pinned_version is None:
                raise ProjectValidationError(
                    "Override source asset is not pinned in assets[]."
                )
            if pinned_version != item["source_version"]:
                raise ProjectValidationError(
                    "Override source_version differs from the project's pinned version."
                )

