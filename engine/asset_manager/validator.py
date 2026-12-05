"""Schema-based validation for asset records and their filesystem paths."""

import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Union

from engine.core.config_loader import load_json
from engine.asset_manager.exceptions import (
    AssetFileMissingError,
    AssetValidationError,
)
from engine.asset_manager.models import Asset
from engine.core.error_handler import PathValidationError
from engine.core.path_manager import resolve_project_path

PathInput = Union[str, Path]
_RFC3339_PATTERN = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])$"
)


class AssetValidator:
    """Validate asset records against the studio schema and project boundary."""

    def __init__(
        self,
        root: PathInput,
        asset_library: PathInput,
        schema_path: PathInput,
    ) -> None:
        requested_root = Path(os.path.abspath(str(root)))
        try:
            self.root = resolve_project_path(requested_root, requested_root)
            resolve_project_path(self.root, self.root)
            self.asset_library = resolve_project_path(
                self.root, asset_library, allowed_root=self.root
            )
            project_root = Path(__file__).resolve().parents[2]
            safe_schema_path = resolve_project_path(
                project_root, schema_path, allowed_root=project_root
            )
        except PathValidationError as error:
            raise AssetValidationError(str(error)) from error
        self.schema = load_json(safe_schema_path, dict)
        if self.schema.get("type") != "object":
            raise AssetValidationError("Asset schema must describe a JSON object.")
        if not isinstance(self.schema.get("properties"), dict):
            raise AssetValidationError("Asset schema must define object properties.")
        if not isinstance(self.schema.get("required"), list):
            raise AssetValidationError("Asset schema must define required fields.")
        if not all(
            isinstance(field, str) and field in self.schema["properties"]
            for field in self.schema["required"]
        ):
            raise AssetValidationError(
                "Asset schema required fields must name declared properties."
            )

    def validate_record(
        self, data: Mapping[str, Any], check_files: bool = False
    ) -> Asset:
        """Validate one record and optionally require its payloads to exist."""
        if not isinstance(data, Mapping):
            raise AssetValidationError("Asset metadata must be a JSON object.")

        properties = self.schema["properties"]
        required = self.schema["required"]
        missing = [field for field in required if field not in data]
        if missing:
            raise AssetValidationError(
                "Asset is missing required fields: {}".format(", ".join(missing))
            )

        if self.schema.get("additionalProperties") is False:
            unexpected = [field for field in data if field not in properties]
            if unexpected:
                raise AssetValidationError(
                    "Asset contains unsupported fields: {}".format(
                        ", ".join(str(field) for field in unexpected)
                    )
                )

        for field, value in data.items():
            if field not in properties:
                continue
            self._validate_value(field, value, properties[field])

        try:
            json.dumps(data, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise AssetValidationError(
                "Asset metadata must contain JSON-serializable values: {}".format(
                    error
                )
            ) from error

        self._validate_record_path(data["file_path"], "file_path", check_files)
        preview_path = data.get("preview_path")
        if preview_path is not None:
            self._validate_record_path(
                preview_path, "preview_path", check_files
            )
        return Asset.from_dict(dict(data))

    def resolve_source_file(self, path: PathInput, field: str = "file_path") -> Path:
        """Resolve an input file and require it to stay within the project root."""
        candidate_path = Path(path)
        if not candidate_path.is_absolute():
            candidate_path = self.root / candidate_path
        try:
            candidate = resolve_project_path(
                self.root, candidate_path, allowed_root=self.root
            )
        except PathValidationError as error:
            raise AssetValidationError(
                "Path for '{}' is unsafe: {}".format(field, error)
            ) from error
        if not candidate.is_file():
            raise AssetFileMissingError(
                "Asset source for '{}' does not exist as a file: {}".format(
                    field, candidate
                )
            )
        return candidate

    def validate_version(self, version: str) -> None:
        """Validate a version string using the configured schema rule."""
        self._validate_value(
            "version",
            version,
            self.schema["properties"]["version"],
        )

    def _validate_value(self, field: str, value: Any, rule: Dict[str, Any]) -> None:
        allowed_types = rule.get("type")
        if allowed_types is not None:
            if not isinstance(allowed_types, list):
                allowed_types = [allowed_types]
            if not any(
                self._matches_type(value, type_name)
                for type_name in allowed_types
            ):
                raise AssetValidationError(
                    "Asset field '{}' has the wrong type; expected {}.".format(
                        field, " or ".join(allowed_types)
                    )
                )

        if isinstance(value, str):
            if len(value) < rule.get("minLength", 0):
                raise AssetValidationError(
                    "Asset field '{}' must not be empty.".format(field)
                )
            pattern = rule.get("pattern")
            if pattern is not None and re.fullmatch(pattern, value) is None:
                raise AssetValidationError(
                    "Asset field '{}' has an invalid value: {!r}.".format(
                        field, value
                    )
                )
            enum = rule.get("enum")
            if enum is not None and value not in enum:
                raise AssetValidationError(
                    "Asset field '{}' must be one of: {}.".format(
                        field, ", ".join(enum)
                    )
                )
            if rule.get("format") == "date-time":
                self._validate_datetime(field, value)

    @staticmethod
    def _matches_type(value: Any, type_name: str) -> bool:
        expected_types = {
            "object": dict,
            "array": list,
            "string": str,
            "boolean": bool,
            "integer": int,
            "number": (int, float),
            "null": type(None),
        }
        expected = expected_types.get(type_name)
        if expected is None:
            raise AssetValidationError(
                "Asset schema uses an unsupported type: {}".format(type_name)
            )
        if type_name in ("integer", "number") and isinstance(value, bool):
            return False
        return isinstance(value, expected)

    @staticmethod
    def _validate_datetime(field: str, value: str) -> None:
        if _RFC3339_PATTERN.fullmatch(value) is None:
            raise AssetValidationError(
                "Asset field '{}' must use RFC 3339 date-time format.".format(field)
            )
        normalized = value[:10] + "T" + value[11:]
        if normalized.endswith("z"):
            normalized = normalized[:-1] + "Z"
        try:
            datetime.fromisoformat(normalized.replace("Z", "+00:00"))
        except ValueError as error:
            raise AssetValidationError(
                "Asset field '{}' contains an invalid RFC 3339 date-time.".format(
                    field
                )
            ) from error

    def _validate_record_path(
        self, relative_value: Any, field: str, check_file: bool
    ) -> None:
        if not isinstance(relative_value, str) or not relative_value.strip():
            raise AssetValidationError(
                "Asset field '{}' must be a non-empty project-relative path.".format(
                    field
                )
            )
        relative_path = Path(relative_value)
        if relative_path.is_absolute() or relative_path.drive:
            raise AssetValidationError(
                "Asset field '{}' must be relative to the studio root.".format(field)
            )

        try:
            resolved = resolve_project_path(
                self.root,
                self.root / relative_path,
                allowed_root=self.asset_library,
            )
        except PathValidationError as error:
            raise AssetValidationError(
                "Path for '{}' is unsafe: {}".format(field, error)
            ) from error
        if check_file and not resolved.is_file():
            raise AssetFileMissingError(
                "Asset {} is missing: {}".format(field, resolved)
            )

