"""Scene-specific validation layered on the shared standard-library schema engine."""

import re
from pathlib import Path
from typing import Any, Dict, Mapping

from engine.core.config_loader import load_json
from engine.core.error_handler import ConfigurationError
from engine.core.schema_validator import JSONSchemaValidator, SchemaValidationError
from engine.scene_manager.models import Scene

_UUID4_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)


class SceneValidationError(ValueError):
    """Raised when scene data or its relationship to a project is invalid."""


class SceneValidator:
    """Validate scene and index manifests using the supported schema subset."""

    def __init__(
        self,
        scene_schema_path: Path,
        index_schema_path: Path,
        legacy_index_schema_path: Path,
    ) -> None:
        self.scene_schema = self._load_schema(scene_schema_path, "scene")
        self.index_schema = self._load_schema(index_schema_path, "scene index")
        self.legacy_index_schema = self._load_schema(
            legacy_index_schema_path,
            "legacy scene index",
        )
        self._scene_validator = JSONSchemaValidator(self.scene_schema)
        self._index_validator = JSONSchemaValidator(self.index_schema)
        self._legacy_index_validator = JSONSchemaValidator(
            self.legacy_index_schema
        )
        if self.scene_schema.get("type") != "object":
            raise SceneValidationError("Scene schema root must have type 'object'.")
        if self.index_schema.get("type") != "object":
            raise SceneValidationError(
                "Scene index schema root must have type 'object'."
            )

    @staticmethod
    def _load_schema(path: Path, label: str) -> Dict[str, Any]:
        try:
            return load_json(path, dict)
        except ConfigurationError as error:
            raise SceneValidationError(
                "Could not load {} schema {}: {}".format(label, path, error)
            ) from error

    def validate_scene(
        self,
        data: Mapping[str, Any],
        expected_project_id: str,
    ) -> Scene:
        """Validate one scene and ensure it belongs to its containing project."""
        if not isinstance(data, Mapping):
            raise SceneValidationError("Scene manifest must be a JSON object.")
        record = dict(data)
        self._validate_utf8_tree(record, "scene")
        try:
            self._scene_validator.validate(record, "scene")
        except SchemaValidationError as error:
            raise SceneValidationError(str(error)) from error
        if record["project_id"] != expected_project_id:
            raise SceneValidationError(
                "Scene project_id does not match its containing project."
            )
        return Scene.from_dict(record)

    def validate_index(
        self,
        data: Mapping[str, Any],
        expected_project_id: str,
    ) -> Dict[str, Any]:
        """Validate the scene ordering index and its uniqueness invariants."""
        if not isinstance(data, Mapping):
            raise SceneValidationError("Scene index must be a JSON object.")
        record = dict(data)
        self._validate_utf8_tree(record, "scene_index")
        try:
            self._index_validator.validate(record, "scene_index")
        except SchemaValidationError as error:
            raise SceneValidationError(str(error)) from error
        if record["project_id"] != expected_project_id:
            raise SceneValidationError(
                "Scene index project_id does not match its containing project."
            )

        self._validate_index_entries(record["scenes"])
        return record

    def validate_legacy_index(
        self,
        data: Mapping[str, Any],
        expected_project_id: str,
    ) -> Dict[str, Any]:
        """Validate the exact pre-v2 index format for a controlled migration."""
        if not isinstance(data, Mapping):
            raise SceneValidationError("Legacy scene index must be a JSON object.")
        record = dict(data)
        self._validate_utf8_tree(record, "legacy_scene_index")
        try:
            self._legacy_index_validator.validate(record, "legacy_scene_index")
        except SchemaValidationError as error:
            raise SceneValidationError(str(error)) from error
        if record["project_id"] != expected_project_id:
            raise SceneValidationError(
                "Legacy scene index project_id does not match its project."
            )
        self._validate_index_entries(record["scenes"])
        return record

    @staticmethod
    def _validate_index_entries(scenes: Any) -> None:
        scene_ids = [item["scene_id"] for item in scenes]
        orders = [item["order"] for item in scenes]
        if len(scene_ids) != len(set(scene_ids)):
            raise SceneValidationError("Scene index contains duplicate scene_id values.")
        if len(orders) != len(set(orders)) or any(order < 0 for order in orders):
            raise SceneValidationError(
                "Scene index orders must be unique non-negative integers."
            )
        if sorted(orders) != list(range(len(orders))):
            raise SceneValidationError(
                "Scene index orders must be contiguous starting at zero."
            )

    @classmethod
    def _validate_utf8_tree(cls, value: Any, location: str) -> None:
        if type(value) is str:
            try:
                value.encode("utf-8", errors="strict")
            except UnicodeEncodeError as error:
                raise SceneValidationError(
                    "{} contains Unicode that cannot be encoded as UTF-8.".format(
                        location
                    )
                ) from error
            return
        if type(value) is dict:
            for key, child in value.items():
                if type(key) is not str:
                    raise SceneValidationError(
                        "{} contains a non-string object key.".format(location)
                    )
                cls._validate_utf8_tree(key, location)
                cls._validate_utf8_tree(child, "{}.{}".format(location, key))
            return
        if type(value) is list:
            for index, child in enumerate(value):
                cls._validate_utf8_tree(child, "{}[{}]".format(location, index))

    @staticmethod
    def validate_scene_id(scene_id: str) -> None:
        """Require a UUID4 before using the identifier in a filesystem path."""
        if not isinstance(scene_id, str) or _UUID4_PATTERN.fullmatch(scene_id) is None:
            raise SceneValidationError("scene_id must be a lowercase UUID4.")

    @staticmethod
    def validate_settings(settings: Any) -> Dict[str, Any]:
        """Require settings to be a JSON object with finite JSON values."""
        if not isinstance(settings, Mapping):
            raise SceneValidationError("Scene settings must be a mapping.")
        record = {"settings": dict(settings)}
        SceneValidator._validate_utf8_tree(record, "scene.settings")
        try:
            JSONSchemaValidator(
                {
                    "type": "object",
                    "properties": {"settings": {"type": "object"}},
                    "required": ["settings"],
                    "additionalProperties": False,
                }
            ).validate(record, "scene")
        except SchemaValidationError as error:
            raise SceneValidationError(str(error)) from error
        return dict(settings)
