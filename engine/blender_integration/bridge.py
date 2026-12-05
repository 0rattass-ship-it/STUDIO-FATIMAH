"""Validated high-level Blender operations."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict

from engine.core.schema_validator import JSONSchemaValidator, SchemaValidationError
from engine.blender_integration.errors import (
    BlenderExecutionError,
    BlenderResponseError,
)
from engine.blender_integration.runner import BlenderRunner

_RESULT_SCHEMAS = {
    "ping": {
        "type": "object",
        "required": ["blender_version", "python_version", "render_engines"],
        "properties": {
            "blender_version": {"type": "string", "minLength": 1},
            "python_version": {"type": "string", "minLength": 1},
            "render_engines": {
                "type": "array",
                "items": {"type": "string"},
            },
        },
        "additionalProperties": False,
    },
    "probe": {
        "type": "object",
        "required": ["blender_version", "python_version", "render_engines"],
        "properties": {
            "blender_version": {"type": "string", "minLength": 1},
            "python_version": {"type": "string", "minLength": 1},
            "render_engines": {
                "type": "array",
                "items": {"type": "string"},
            },
        },
        "additionalProperties": False,
    },
    "init_scene": {
        "type": "object",
        "required": [
            "scene_path",
            "render_engine",
            "unit_system",
            "length_unit",
            "unit_scale",
            "object_count",
        ],
        "properties": {
            "scene_path": {"type": "string", "minLength": 1},
            "render_engine": {"type": "string", "minLength": 1},
            "unit_system": {"type": "string", "enum": ["METRIC"]},
            "length_unit": {"type": "string", "enum": ["METERS"]},
            "unit_scale": {"type": "number"},
            "object_count": {"type": "integer"},
        },
        "additionalProperties": False,
    },
    "import_asset": {
        "type": "object",
        "required": ["scene_path", "asset_path", "imported_objects"],
        "properties": {
            "scene_path": {"type": "string", "minLength": 1},
            "asset_path": {"type": "string", "minLength": 1},
            "imported_objects": {
                "type": "array",
                "items": {"type": "string"},
            },
        },
        "additionalProperties": False,
    },
}


@dataclass(frozen=True)
class BlenderResult:
    """A validated operation name and its structured result data."""

    operation: str
    data: Dict[str, Any]


class BlenderBridge:
    """Expose typed operations over the Blender subprocess protocol."""

    def __init__(self, runner: BlenderRunner = None) -> None:
        self.runner = BlenderRunner() if runner is None else runner

    def ping(self) -> BlenderResult:
        return self._execute("ping")

    def probe(self) -> BlenderResult:
        return self._execute("probe")

    def init_scene(self, scene_path: Path) -> BlenderResult:
        return self._execute("init_scene", scene_path=scene_path)

    def import_asset(self, scene_path: Path, asset_path: Path) -> BlenderResult:
        return self._execute(
            "import_asset",
            scene_path=scene_path,
            asset_path=asset_path,
        )

    def _execute(self, operation: str, **parameters: Any) -> BlenderResult:
        response = self.runner.run(operation, **parameters)
        if type(response.get("ok")) is not bool:
            raise BlenderResponseError(
                "Blender response is missing a boolean ok field."
            )
        if response.get("operation") != operation:
            raise BlenderResponseError(
                "Blender response operation does not match the request."
            )
        if response.get("ok") is not True:
            details = response.get("error")
            message = (
                details.get("message", "Blender operation failed.")
                if isinstance(details, dict)
                else "Blender operation failed."
            )
            raise BlenderExecutionError(operation, message)
        result = response.get("result")
        if not isinstance(result, dict):
            raise BlenderResponseError(
                "Blender response result must be a JSON object."
            )
        try:
            JSONSchemaValidator(_RESULT_SCHEMAS[operation]).validate(
                result,
                "Blender {} result".format(operation),
            )
        except SchemaValidationError as error:
            raise BlenderResponseError(
                "Blender response for {!r} has an invalid shape: {}".format(
                    operation, error
                )
            ) from error
        return BlenderResult(operation, dict(result))
