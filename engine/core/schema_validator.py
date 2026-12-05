"""Strict validation for the JSON Schema subset used by studio manifests."""

import json
import math
import re
from datetime import datetime
from typing import Any, Mapping

_SUPPORTED_KEYWORDS = {
    "type",
    "properties",
    "required",
    "additionalProperties",
    "items",
    "enum",
    "pattern",
    "minLength",
    "format",
}
_ROOT_METADATA_KEYWORDS = {"$schema", "title"}
_JSON_TYPES = {
    "object",
    "array",
    "string",
    "boolean",
    "integer",
    "number",
    "null",
}
_RFC3339_PATTERN = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])$"
)


class SchemaValidationError(ValueError):
    """Raised when a schema definition or document violates supported rules."""


class JSONSchemaValidator:
    """Validate documents against a deliberately bounded JSON Schema subset."""

    def __init__(self, schema: Mapping[str, Any]) -> None:
        if not isinstance(schema, Mapping):
            raise SchemaValidationError("Schema rules must be JSON objects.")
        self.schema = dict(schema)
        self._validate_schema_definition(self.schema, is_root=True)

    def validate(self, data: Any, location: str = "document") -> None:
        """Validate strict JSON-compatible data against the loaded schema."""
        self._validate_json_value(data, location)
        try:
            json.dumps(data, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise SchemaValidationError(
                "{} is not strict JSON data: {}".format(location, error)
            ) from error
        self.validate_value(data, self.schema, location)

    def validate_value(
        self,
        value: Any,
        schema: Mapping[str, Any],
        location: str,
    ) -> None:
        """Validate one value against a schema node."""
        schema_type = schema.get("type")
        if schema_type is not None:
            allowed_types = (
                schema_type if isinstance(schema_type, list) else [schema_type]
            )
            if not any(self._matches_type(value, item) for item in allowed_types):
                raise SchemaValidationError(
                    "{} has an invalid type; expected {}.".format(
                        location, " or ".join(allowed_types)
                    )
                )

        if "enum" in schema and value not in schema["enum"]:
            raise SchemaValidationError(
                "{} must be one of the declared enum values.".format(location)
            )

        if isinstance(value, str):
            if len(value) < schema.get("minLength", 0):
                raise SchemaValidationError(
                    "{} is shorter than minLength.".format(location)
                )
            pattern = schema.get("pattern")
            if pattern is not None and re.fullmatch(pattern, value) is None:
                raise SchemaValidationError(
                    "{} does not match its required pattern.".format(location)
                )
            if schema.get("format") == "date-time":
                self._validate_datetime(value, location)

        if isinstance(value, dict):
            properties = schema.get("properties", {})
            required = schema.get("required", [])
            missing = set(required).difference(value)
            if missing:
                raise SchemaValidationError(
                    "{} is missing required field(s): {}.".format(
                        location, ", ".join(sorted(missing))
                    )
                )
            if schema.get("additionalProperties", True) is False:
                extra = set(value).difference(properties)
                if extra:
                    raise SchemaValidationError(
                        "{} contains unsupported field(s): {}.".format(
                            location, ", ".join(sorted(str(item) for item in extra))
                        )
                    )
            for key, child in value.items():
                if key in properties:
                    self.validate_value(
                        child,
                        properties[key],
                        "{}.{}".format(location, key),
                    )

        if isinstance(value, list) and "items" in schema:
            for index, child in enumerate(value):
                self.validate_value(
                    child,
                    schema["items"],
                    "{}[{}]".format(location, index),
                )

    def _validate_schema_definition(
        self,
        schema: Any,
        is_root: bool = False,
    ) -> None:
        if not isinstance(schema, dict):
            raise SchemaValidationError("Schema rules must be JSON objects.")

        allowed = set(_SUPPORTED_KEYWORDS)
        if is_root:
            allowed.update(_ROOT_METADATA_KEYWORDS)
        unknown = set(schema).difference(allowed)
        if unknown:
            raise SchemaValidationError(
                "Unsupported schema keyword(s): {}.".format(
                    ", ".join(sorted(str(item) for item in unknown))
                )
            )

        schema_type = schema.get("type")
        if schema_type is not None:
            types = schema_type if isinstance(schema_type, list) else [schema_type]
            if not types or any(
                not isinstance(item, str) or item not in _JSON_TYPES
                for item in types
            ):
                raise SchemaValidationError(
                    "Schema contains an unsupported or invalid JSON type."
                )

        properties = schema.get("properties")
        if properties is not None:
            if not isinstance(properties, dict):
                raise SchemaValidationError(
                    "Schema properties must be an object."
                )
            for child in properties.values():
                self._validate_schema_definition(child)

        required = schema.get("required")
        if required is not None and (
            not isinstance(required, list)
            or any(not isinstance(item, str) for item in required)
        ):
            raise SchemaValidationError(
                "Schema required must be a string array."
            )
        if required is not None and not set(required).issubset(
            set(properties or {})
        ):
            raise SchemaValidationError(
                "Schema required fields must be declared in properties."
            )

        additional = schema.get("additionalProperties")
        if additional is not None and not isinstance(additional, bool):
            raise SchemaValidationError(
                "Schema additionalProperties must be a boolean."
            )

        if "items" in schema:
            self._validate_schema_definition(schema["items"])

        if "enum" in schema and not isinstance(schema["enum"], list):
            raise SchemaValidationError("Schema enum must be an array.")

        pattern = schema.get("pattern")
        if pattern is not None:
            if not isinstance(pattern, str):
                raise SchemaValidationError("Schema pattern must be a string.")
            try:
                re.compile(pattern)
            except re.error as error:
                raise SchemaValidationError(
                    "Schema contains an invalid regular expression: {}".format(error)
                ) from error

        min_length = schema.get("minLength")
        if min_length is not None and (
            not isinstance(min_length, int)
            or isinstance(min_length, bool)
            or min_length < 0
        ):
            raise SchemaValidationError(
                "Schema minLength must be non-negative."
            )

        schema_format = schema.get("format")
        if schema_format is not None and schema_format != "date-time":
            raise SchemaValidationError(
                "Unsupported schema format: {}".format(schema_format)
            )

    @staticmethod
    def _matches_type(value: Any, type_name: str) -> bool:
        if type_name == "object":
            return isinstance(value, dict)
        if type_name == "array":
            return isinstance(value, list)
        if type_name == "string":
            return isinstance(value, str)
        if type_name == "boolean":
            return isinstance(value, bool)
        if type_name == "integer":
            return isinstance(value, int) and not isinstance(value, bool)
        if type_name == "number":
            return (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and (not isinstance(value, float) or math.isfinite(value))
            )
        if type_name == "null":
            return value is None
        return False

    @staticmethod
    def _validate_datetime(value: str, location: str) -> None:
        if _RFC3339_PATTERN.fullmatch(value) is None:
            raise SchemaValidationError(
                "{} must use RFC 3339 date-time format.".format(location)
            )
        normalized = value[:10] + "T" + value[11:]
        if normalized.endswith("z"):
            normalized = normalized[:-1] + "Z"
        try:
            datetime.fromisoformat(normalized.replace("Z", "+00:00"))
        except ValueError as error:
            raise SchemaValidationError(
                "{} contains an invalid RFC 3339 date-time.".format(location)
            ) from error

    @classmethod
    def _validate_json_value(cls, value: Any, location: str) -> None:
        if value is None or isinstance(value, (str, bool, int)):
            return
        if isinstance(value, float):
            if not math.isfinite(value):
                raise SchemaValidationError(
                    "{} contains a non-finite number.".format(location)
                )
            return
        if isinstance(value, list):
            for index, child in enumerate(value):
                cls._validate_json_value(
                    child,
                    "{}[{}]".format(location, index),
                )
            return
        if isinstance(value, dict):
            for key, child in value.items():
                if not isinstance(key, str):
                    raise SchemaValidationError(
                        "{} contains a non-string object key.".format(location)
                    )
                cls._validate_json_value(
                    child,
                    "{}.{}".format(location, key),
                )
            return
        raise SchemaValidationError(
            "{} contains a non-JSON value of type {}.".format(
                location, type(value).__name__
            )
        )
