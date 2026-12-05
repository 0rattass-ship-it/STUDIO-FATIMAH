"""Tests for the standard-library JSON Schema subset shared by manifests."""

import unittest

from engine.core.schema_validator import JSONSchemaValidator, SchemaValidationError


class JSONSchemaValidatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.validator = JSONSchemaValidator(
            {
                "$schema": "http://json-schema.org/draft-07/schema#",
                "title": "Test record",
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "created_at"],
                "properties": {
                    "name": {
                        "type": "string",
                        "minLength": 1,
                        "pattern": "^[A-Za-z ]+$",
                    },
                    "created_at": {
                        "type": "string",
                        "format": "date-time",
                    },
                    "count": {"type": "integer"},
                },
            }
        )

    def test_accepts_document_matching_supported_rules(self) -> None:
        self.validator.validate(
            {
                "name": "Scene One",
                "created_at": "2025-01-02T03:04:05Z",
                "count": 2,
            }
        )

    def test_enforces_required_min_length_pattern_and_additional_properties(self) -> None:
        invalid_documents = (
            {"name": "Scene", "created_at": "2025-01-02T03:04:05Z", "extra": 1},
            {"name": "", "created_at": "2025-01-02T03:04:05Z"},
            {"name": "Scene-1", "created_at": "2025-01-02T03:04:05Z"},
            {"name": "Scene"},
        )
        for document in invalid_documents:
            with self.subTest(document=document):
                with self.assertRaises(SchemaValidationError):
                    self.validator.validate(document)

    def test_rejects_non_rfc3339_datetime(self) -> None:
        with self.assertRaisesRegex(SchemaValidationError, "RFC 3339"):
            self.validator.validate(
                {"name": "Scene", "created_at": "2025-02-31T03:04:05Z"}
            )

    def test_rejects_non_finite_json_values(self) -> None:
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                with self.assertRaises(SchemaValidationError):
                    self.validator.validate(
                        {
                            "name": "Scene",
                            "created_at": "2025-01-02T03:04:05Z",
                            "count": value,
                        }
                    )

    def test_rejects_unsupported_schema_keyword(self) -> None:
        with self.assertRaisesRegex(SchemaValidationError, "Unsupported"):
            JSONSchemaValidator(
                {
                    "type": "object",
                    "minimum": 1,
                }
            )

    def test_metadata_is_allowed_only_at_schema_root(self) -> None:
        with self.assertRaisesRegex(SchemaValidationError, "Unsupported"):
            JSONSchemaValidator(
                {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "title": "Name",
                        }
                    },
                }
            )


if __name__ == "__main__":
    unittest.main()
