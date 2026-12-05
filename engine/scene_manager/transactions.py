"""Durable, forward-only transactions for scene manifests and their index."""

import base64
import hashlib
import json
import math
import os
import re
import stat
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from engine.core.schema_validator import JSONSchemaValidator, SchemaValidationError
from engine.scene_manager.repository import SceneStorageError
from engine.scene_manager.validator import SceneValidationError, SceneValidator

SERIALIZATION_PROFILE = "fatimah-scene-json-v1"
JOURNAL_SCHEMA_VERSION = 1
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_VERSION_PATTERN = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$"
)
_UUID4_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)


class SerializationProfileError(SceneStorageError):
    """Raised when a journal requires an unsupported serialization profile."""


class SceneTransactionConflictError(SceneStorageError):
    """Raised when a committed scene transaction conflicts with disk state."""


class SceneJournalNotPublishedError(SceneStorageError):
    """Raised only after a successful check proves no final journal exists."""

    def __init__(self, transaction_id: str, cause: Exception) -> None:
        self.transaction_id = transaction_id
        super().__init__(
            "Scene transaction {} was not published: {}".format(
                transaction_id, cause
            )
        )


class ScenePublicationUnknownError(SceneStorageError):
    """Raised when journal publication cannot be determined safely."""

    def __init__(self, transaction_id: Optional[str], cause: Exception) -> None:
        self.transaction_id = transaction_id
        label = transaction_id if transaction_id is not None else "unknown"
        super().__init__(
            "Scene transaction {} has an unknown journal publication state: {}"
            .format(label, cause)
        )


class SceneJournalConflictError(SceneTransactionConflictError):
    """Raised when a published journal is invalid or conflicts with this operation."""


class SceneRecoveryPendingError(SceneStorageError):
    """Raised when a committed transaction needs a later recovery attempt."""

    def __init__(self, transaction_id: str, cause: Exception) -> None:
        self.transaction_id = transaction_id
        super().__init__(
            "Scene transaction {} is committed but recovery is pending: {}".format(
                transaction_id, cause
            )
        )


def _require_supported_profile(profile: str = SERIALIZATION_PROFILE) -> None:
    if profile != SERIALIZATION_PROFILE:
        raise SerializationProfileError(
            "Unsupported scene serialization profile: {}".format(profile)
        )
    if sys.implementation.name != "cpython" or sys.version_info[:2] != (3, 13):
        raise SerializationProfileError(
            "{} requires CPython 3.13.x; found {} {}.".format(
                SERIALIZATION_PROFILE,
                sys.implementation.name,
                sys.version.split()[0],
            )
        )


def _validate_json_tree(value: Any, location: str = "document") -> None:
    if value is None or type(value) is bool or type(value) is int:
        return
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("{} contains a non-finite number.".format(location))
        return
    if type(value) is str:
        value.encode("utf-8", errors="strict")
        return
    if type(value) is list:
        for index, child in enumerate(value):
            _validate_json_tree(child, "{}[{}]".format(location, index))
        return
    if type(value) is dict:
        for key, child in value.items():
            if type(key) is not str:
                raise ValueError("{} contains a non-string object key.".format(location))
            key.encode("utf-8", errors="strict")
            _validate_json_tree(child, "{}.{}".format(location, key))
        return
    raise ValueError(
        "{} contains a non-JSON value of type {}.".format(
            location, type(value).__name__
        )
    )


def canonical_json_bytes(value: Any) -> bytes:
    """Serialize strict JSON using the pinned scene profile and one final newline."""
    _require_supported_profile()
    _validate_json_tree(value)
    text = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return (text + "\n").encode("utf-8", errors="strict")


def _reject_constant(value: str) -> None:
    raise ValueError("Non-standard JSON numeric constant is not permitted: {}".format(value))


def _reject_duplicate_pairs(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON object key: {}".format(key))
        result[key] = value
    return result


def strict_json_loads(data: bytes, location: str = "JSON document") -> Any:
    """Decode UTF-8 JSON while rejecting BOMs, duplicate keys, and invalid values."""
    if data.startswith(b"\xef\xbb\xbf"):
        raise ValueError("{} must not contain a UTF-8 BOM.".format(location))
    text = data.decode("utf-8", errors="strict")
    value = json.loads(
        text,
        parse_constant=_reject_constant,
        object_pairs_hook=_reject_duplicate_pairs,
    )
    _validate_json_tree(value, location)
    return value


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class SceneTransactionJournal:
    """Publish and recover immutable transaction records for one project."""

    def __init__(
        self,
        repository: Any,
        validator: SceneValidator,
        schema_path: Path,
    ) -> None:
        self.repository = repository
        self.validator = validator
        schema_data = strict_json_loads(
            Path(schema_path).read_bytes(),
            "scene transaction schema",
        )
        self.schema_validator = JSONSchemaValidator(schema_data)

    def build_record(
        self,
        operation: str,
        project_id: str,
        scene_id: Optional[str],
        previous_scene_bytes: Optional[bytes],
        previous_version: Optional[str],
        target_scene: Optional[Mapping[str, Any]],
        target_index: Mapping[str, Any],
        snapshot_relative_path: Optional[str],
        previous_index_bytes: Optional[bytes],
    ) -> Dict[str, Any]:
        _require_supported_profile()
        transaction_id = str(uuid.uuid4())
        target_scene_record = dict(target_scene) if target_scene is not None else None
        target_scene_bytes = (
            canonical_json_bytes(target_scene_record)
            if target_scene_record is not None
            else None
        )
        target_index_record = dict(target_index)
        target_index_bytes = canonical_json_bytes(target_index_record)

        record: Dict[str, Any] = {
            "journal_schema_version": JOURNAL_SCHEMA_VERSION,
            "serialization_profile": SERIALIZATION_PROFILE,
            "transaction_id": transaction_id,
            "project_id": project_id,
            "operation": operation,
            "scene_id": scene_id,
            "previous_scene_sha256": (
                _sha256(previous_scene_bytes)
                if previous_scene_bytes is not None
                else None
            ),
            "previous_version": previous_version,
            "target_scene": target_scene_record,
            "target_scene_bytes_b64": (
                base64.b64encode(target_scene_bytes).decode("ascii")
                if target_scene_bytes is not None
                else None
            ),
            "target_scene_sha256": (
                _sha256(target_scene_bytes)
                if target_scene_bytes is not None
                else None
            ),
            "snapshot_relative_path": snapshot_relative_path,
            "snapshot_sha256": (
                _sha256(target_scene_bytes)
                if target_scene_bytes is not None
                else None
            ),
            "previous_index_sha256": (
                _sha256(previous_index_bytes)
                if previous_index_bytes is not None
                else None
            ),
            "target_index": target_index_record,
            "target_index_sha256": _sha256(target_index_bytes),
        }
        record["record_sha256"] = _sha256(canonical_json_bytes(record))
        self.validate_record(record, project_id)
        return record

    def validate_record(
        self,
        record: Mapping[str, Any],
        expected_project_id: str,
    ) -> Dict[str, Any]:
        _require_supported_profile(record.get("serialization_profile", ""))
        try:
            self.schema_validator.validate(dict(record), "scene_transaction")
        except SchemaValidationError as error:
            raise SceneTransactionConflictError(
                "Scene transaction schema validation failed: {}".format(error)
            ) from error

        data = dict(record)
        if data["project_id"] != expected_project_id:
            raise SceneTransactionConflictError(
                "Scene transaction project_id does not match its project."
            )
        transaction_id = data["transaction_id"]
        if (
            _UUID4_PATTERN.fullmatch(transaction_id) is None
            or str(uuid.UUID(transaction_id)) != transaction_id
        ):
            raise SceneTransactionConflictError(
                "Scene transaction_id is not a canonical UUID4."
            )

        unsigned = dict(data)
        stored_record_hash = unsigned.pop("record_sha256")
        if _sha256(canonical_json_bytes(unsigned)) != stored_record_hash:
            raise SceneTransactionConflictError(
                "Scene transaction record_sha256 does not match its contents."
            )

        try:
            target_index_bytes = canonical_json_bytes(data["target_index"])
        except (TypeError, ValueError, UnicodeError) as error:
            raise SceneTransactionConflictError(
                "Scene transaction target index is not strict JSON: {}".format(error)
            ) from error
        if _sha256(target_index_bytes) != data["target_index_sha256"]:
            raise SceneTransactionConflictError(
                "Scene transaction target index hash is invalid."
            )
        try:
            index = self.validator.validate_index(
                data["target_index"],
                expected_project_id,
            )
        except SceneValidationError as error:
            raise SceneTransactionConflictError(
                "Scene transaction target index is invalid: {}".format(error)
            ) from error

        operation = data["operation"]
        if operation == "reorder":
            if any(
                data[field] is not None
                for field in (
                    "scene_id",
                    "previous_scene_sha256",
                    "previous_version",
                    "target_scene",
                    "target_scene_bytes_b64",
                    "target_scene_sha256",
                    "snapshot_relative_path",
                    "snapshot_sha256",
                )
            ):
                raise SceneTransactionConflictError(
                    "Reorder transaction contains scene-version fields."
                )
            if data["previous_index_sha256"] is None:
                raise SceneTransactionConflictError(
                    "Reorder transaction must identify the previous index."
                )
            return data

        scene_id = data["scene_id"]
        if _UUID4_PATTERN.fullmatch(scene_id) is None:
            raise SceneTransactionConflictError(
                "Scene transaction has an invalid scene_id."
            )
        if data["target_scene"] is None:
            raise SceneTransactionConflictError(
                "Scene transaction is missing its complete target scene."
            )
        try:
            scene_bytes = base64.b64decode(
                data["target_scene_bytes_b64"],
                validate=True,
            )
            parsed_scene = strict_json_loads(
                scene_bytes,
                "scene transaction target scene",
            )
            target_scene = self.validator.validate_scene(
                data["target_scene"],
                expected_project_id,
            )
            parsed_validated_scene = self.validator.validate_scene(
                parsed_scene,
                expected_project_id,
            )
        except (ValueError, UnicodeError, SceneValidationError) as error:
            raise SceneTransactionConflictError(
                "Scene transaction target scene is invalid: {}".format(error)
            ) from error
        if type(parsed_scene) is not dict or not self._strict_equal(
            parsed_scene,
            data["target_scene"],
        ):
            raise SceneTransactionConflictError(
                "Encoded target scene bytes differ from target_scene."
            )
        if scene_bytes != canonical_json_bytes(data["target_scene"]):
            raise SceneTransactionConflictError(
                "Encoded target scene is not the canonical serialization of "
                "target_scene."
            )
        if (
            target_scene.scene_id != scene_id
            or parsed_validated_scene.to_dict() != target_scene.to_dict()
            or _sha256(scene_bytes) != data["target_scene_sha256"]
            or _sha256(scene_bytes) != data["snapshot_sha256"]
        ):
            raise SceneTransactionConflictError(
                "Scene transaction target scene identity or digest is invalid."
            )
        expected_snapshot = "scenes/{}/versions/{}.json".format(
            scene_id,
            target_scene.version,
        )
        if data["snapshot_relative_path"] != expected_snapshot:
            raise SceneTransactionConflictError(
                "Scene transaction snapshot path does not match its scene identity."
            )
        if operation == "create":
            if data["previous_scene_sha256"] is not None or data["previous_version"] is not None:
                raise SceneTransactionConflictError(
                    "Create transaction unexpectedly has a previous scene state."
                )
            if target_scene.version != "0.1.0" or target_scene.status != "active":
                raise SceneTransactionConflictError(
                    "Create transaction has an invalid initial scene state."
                )
        else:
            if (
                data["previous_scene_sha256"] is None
                or data["previous_version"] is None
                or _VERSION_PATTERN.fullmatch(data["previous_version"]) is None
            ):
                raise SceneTransactionConflictError(
                    "Scene transaction is missing its previous scene state."
                )
            if operation == "archive" and target_scene.status != "archived":
                raise SceneTransactionConflictError(
                    "Archive transaction target scene is not archived."
                )
            if operation == "update" and target_scene.status != "active":
                raise SceneTransactionConflictError(
                    "Update transaction target scene is not active."
                )

        index_entry = next(
            (item for item in index["scenes"] if item["scene_id"] == scene_id),
            None,
        )
        if (
            index_entry is None
            or index_entry["scene_version"] != target_scene.version
        ):
            raise SceneTransactionConflictError(
                "Target index does not reference the target scene version."
            )
        return data

    def publish_and_apply(
        self,
        project_directory: Path,
        record: Mapping[str, Any],
    ) -> None:
        data = self.validate_record(
            record,
            record["project_id"],
        )
        publication_error: Optional[Exception] = None
        try:
            self.repository.publish_transaction_record(
                project_directory,
                data["transaction_id"],
                canonical_json_bytes(data),
            )
        except Exception as error:
            publication_error = error

        try:
            transaction_directory = self.repository.transaction_directory(
                project_directory
            )
            journal_path = transaction_directory / "{}.json".format(
                data["transaction_id"]
            )
            published = self._read_published_journal(
                project_directory,
                journal_path,
                data["transaction_id"],
            )
        except SceneJournalConflictError:
            raise
        except ScenePublicationUnknownError:
            raise
        except Exception as inspection_error:
            raise ScenePublicationUnknownError(
                data["transaction_id"],
                RuntimeError(
                    "Could not inspect the final journal path{}: {}".format(
                        " after publication failed ({})".format(publication_error)
                        if publication_error is not None
                        else "",
                        inspection_error,
                    )
                ),
            ) from inspection_error

        if published is None:
            if publication_error is None:
                raise ScenePublicationUnknownError(
                    data["transaction_id"],
                    RuntimeError(
                        "Journal publication returned successfully, but the "
                        "final journal is absent."
                    ),
                )
            raise SceneJournalNotPublishedError(
                data["transaction_id"],
                publication_error,
            ) from publication_error

        data = self._validate_published_record(
            journal_path,
            published,
            data["project_id"],
            expected_record=data,
        )

        try:
            self._apply_record(project_directory, data)
            self._verify_and_remove_record(project_directory, data)
        except SceneTransactionConflictError:
            raise
        except Exception as error:
            raise SceneRecoveryPendingError(data["transaction_id"], error) from error

    def _directory_identity(
        self,
        path: Path,
        transaction_id: Optional[str],
        description: str,
    ) -> Tuple[int, int]:
        try:
            info = path.lstat()
        except Exception as error:
            raise ScenePublicationUnknownError(
                transaction_id,
                RuntimeError(
                    "Could not inspect {} directory identity: {}".format(
                        description, error
                    )
                ),
            ) from error
        return self._directory_identity_from_info(
            info,
            path,
            transaction_id,
            description,
        )

    def _directory_identity_from_info(
        self,
        info: os.stat_result,
        path: Path,
        transaction_id: Optional[str],
        description: str,
    ) -> Tuple[int, int]:
        if not stat.S_ISDIR(info.st_mode):
            raise ScenePublicationUnknownError(
                transaction_id,
                RuntimeError(
                    "{} is not a directory: {}".format(description, path)
                ),
            )
        device = getattr(info, "st_dev", None)
        inode = getattr(info, "st_ino", None)
        if (
            type(device) is not int
            or type(inode) is not int
            or device < 0
            or inode <= 0
        ):
            raise ScenePublicationUnknownError(
                transaction_id,
                RuntimeError(
                    "Could not reliably identify {} directory.".format(description)
                ),
            )
        return device, inode

    def _require_directory_identity(
        self,
        path: Path,
        expected_identity: Tuple[int, int],
        transaction_id: Optional[str],
        description: str,
    ) -> None:
        actual_identity = self._directory_identity(
            path,
            transaction_id,
            description,
        )
        if actual_identity != expected_identity:
            raise ScenePublicationUnknownError(
                transaction_id,
                RuntimeError(
                    "{} directory identity changed during inspection.".format(
                        description
                    )
                ),
            )

    def recover_project(self, project_directory: Path, project_id: str) -> None:
        project_directory = Path(project_directory)
        try:
            project_identity = self._directory_identity(
                project_directory,
                None,
                "project",
            )
            scenes_directory = self.repository.scenes_directory(project_directory)
            transaction_directory = self.repository.safe_path(
                scenes_directory / ".transactions",
                scenes_directory,
            )
            scenes_identity = self._directory_identity(
                scenes_directory,
                None,
                "scenes",
            )
            self._require_directory_identity(
                project_directory,
                project_identity,
                None,
                "project",
            )
            self._require_directory_identity(
                scenes_directory,
                scenes_identity,
                None,
                "scenes",
            )
        except ScenePublicationUnknownError:
            raise
        except Exception as error:
            raise ScenePublicationUnknownError(
                None,
                RuntimeError(
                    "Could not validate the recovery directories: {}".format(error)
                ),
            ) from error

        try:
            directory_info = transaction_directory.lstat()
        except FileNotFoundError:
            self._require_directory_identity(
                scenes_directory,
                scenes_identity,
                None,
                "scenes",
            )
            self._require_directory_identity(
                project_directory,
                project_identity,
                None,
                "project",
            )
            return
        except Exception as error:
            raise ScenePublicationUnknownError(
                None,
                RuntimeError(
                    "Could not inspect the transaction directory: {}".format(error)
                ),
            ) from error
        if not stat.S_ISDIR(directory_info.st_mode):
            raise SceneJournalConflictError(
                "Scene transaction path exists but is not a directory."
            )
        transaction_identity = self._directory_identity_from_info(
            directory_info,
            transaction_directory,
            None,
            "transaction",
        )
        self._require_directory_identity(
            scenes_directory,
            scenes_identity,
            None,
            "scenes",
        )
        self._require_directory_identity(
            project_directory,
            project_identity,
            None,
            "project",
        )
        self._require_directory_identity(
            transaction_directory,
            transaction_identity,
            None,
            "transaction",
        )

        try:
            with os.scandir(str(transaction_directory)) as entries:
                paths = sorted(
                    Path(entry.path)
                    for entry in entries
                    if entry.name.endswith(".json")
                )
        except OSError as error:
            raise ScenePublicationUnknownError(
                None,
                RuntimeError(
                    "Could not enumerate transaction records: {}".format(error)
                ),
            ) from error

        self._require_directory_identity(
            transaction_directory,
            transaction_identity,
            None,
            "transaction",
        )
        self._require_directory_identity(
            scenes_directory,
            scenes_identity,
            None,
            "scenes",
        )
        self._require_directory_identity(
            project_directory,
            project_identity,
            None,
            "project",
        )

        if len(paths) > 1:
            raise SceneJournalConflictError(
                "Multiple committed scene transactions exist; evidence was retained: "
                "{}".format(", ".join(path.name for path in paths))
            )
        if not paths:
            return
        journal_path = paths[0]
        journal_bytes = self._read_published_journal(
            project_directory,
            journal_path,
            journal_path.stem,
            expected_project_identity=project_identity,
            expected_scenes_identity=scenes_identity,
            expected_transaction_identity=transaction_identity,
        )
        if journal_bytes is None:
            raise ScenePublicationUnknownError(
                journal_path.stem,
                RuntimeError(
                    "Journal disappeared after directory enumeration."
                ),
            )

        try:
            validated = self._validate_published_record(
                journal_path,
                journal_bytes,
                project_id,
            )
        except SceneJournalConflictError:
            raise
        except Exception as error:
            raise SceneJournalConflictError(
                "Published journal is corrupt or unsupported; evidence was retained: "
                "{}".format(error)
            ) from error

        try:
            self._apply_record(project_directory, validated)
            self._verify_and_remove_record(project_directory, validated)
        except SceneTransactionConflictError:
            raise
        except Exception as error:
            raise SceneRecoveryPendingError(
                validated["transaction_id"],
                error,
            ) from error

    def _read_published_journal(
        self,
        project_directory: Path,
        journal_path: Path,
        transaction_id: str,
        expected_project_identity: Optional[Tuple[int, int]] = None,
        expected_scenes_identity: Optional[Tuple[int, int]] = None,
        expected_transaction_identity: Optional[Tuple[int, int]] = None,
    ) -> Optional[bytes]:
        try:
            project_directory = Path(project_directory)
            project_identity = self._directory_identity(
                project_directory,
                transaction_id,
                "project",
            )
            scenes_directory = self.repository.scenes_directory(project_directory)
            transaction_directory = self.repository.safe_path(
                scenes_directory / ".transactions",
                scenes_directory,
            )
            scenes_identity = self._directory_identity(
                scenes_directory,
                transaction_id,
                "scenes",
            )
            transaction_identity = self._directory_identity(
                transaction_directory,
                transaction_id,
                "transaction",
            )
        except Exception as error:
            if isinstance(error, ScenePublicationUnknownError):
                raise
            raise ScenePublicationUnknownError(
                transaction_id,
                RuntimeError(
                    "Could not validate the transaction directory: {}".format(error)
                ),
            ) from error

        expected_identities = (
            (project_identity, expected_project_identity, "project"),
            (scenes_identity, expected_scenes_identity, "scenes"),
            (
                transaction_identity,
                expected_transaction_identity,
                "transaction",
            ),
        )
        for actual, expected, description in expected_identities:
            if expected is not None and actual != expected:
                raise ScenePublicationUnknownError(
                    transaction_id,
                    RuntimeError(
                        "{} directory identity changed before journal inspection."
                        .format(description)
                    ),
                )

        self._require_directory_identity(
            scenes_directory,
            scenes_identity,
            transaction_id,
            "scenes",
        )
        self._require_directory_identity(
            project_directory,
            project_identity,
            transaction_id,
            "project",
        )
        self._require_directory_identity(
            transaction_directory,
            transaction_identity,
            transaction_id,
            "transaction",
        )

        try:
            journal_info = journal_path.lstat()
        except FileNotFoundError:
            self._require_directory_identity(
                transaction_directory,
                transaction_identity,
                transaction_id,
                "transaction",
            )
            self._require_directory_identity(
                scenes_directory,
                scenes_identity,
                transaction_id,
                "scenes",
            )
            self._require_directory_identity(
                project_directory,
                project_identity,
                transaction_id,
                "project",
            )
            return None
        except Exception as error:
            raise ScenePublicationUnknownError(
                transaction_id,
                RuntimeError("Could not inspect the final journal entry: {}".format(error)),
            ) from error
        self._require_directory_identity(
            transaction_directory,
            transaction_identity,
            transaction_id,
            "transaction",
        )
        self._require_directory_identity(
            scenes_directory,
            scenes_identity,
            transaction_id,
            "scenes",
        )
        self._require_directory_identity(
            project_directory,
            project_identity,
            transaction_id,
            "project",
        )

        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if (
            not stat.S_ISREG(journal_info.st_mode)
            or stat.S_ISLNK(journal_info.st_mode)
            or getattr(journal_info, "st_file_attributes", 0) & reparse_flag
        ):
            raise SceneJournalConflictError(
                "A non-regular or reparse entry occupies the final journal path; "
                "evidence was retained."
            )

        try:
            safe_journal = self.repository.safe_path(
                journal_path,
                transaction_directory,
            )
            journal_bytes = self.repository.read_file_bytes_optional(
                safe_journal,
                transaction_directory,
                allow_hardlinks=True,
            )
        except Exception as error:
            raise ScenePublicationUnknownError(
                transaction_id,
                RuntimeError("Could not read the final journal entry: {}".format(error)),
            ) from error
        if journal_bytes is None:
            raise ScenePublicationUnknownError(
                transaction_id,
                RuntimeError(
                    "Final journal entry disappeared during inspection."
                ),
            )
        self._require_directory_identity(
            transaction_directory,
            transaction_identity,
            transaction_id,
            "transaction",
        )
        self._require_directory_identity(
            scenes_directory,
            scenes_identity,
            transaction_id,
            "scenes",
        )
        self._require_directory_identity(
            project_directory,
            project_identity,
            transaction_id,
            "project",
        )
        return journal_bytes

    def _validate_published_record(
        self,
        journal_path: Path,
        journal_bytes: bytes,
        expected_project_id: str,
        expected_record: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        try:
            record = strict_json_loads(
                journal_bytes,
                "scene transaction {}".format(journal_path.name),
            )
            if type(record) is not dict:
                raise ValueError("Journal must contain a JSON object.")
            if journal_path.name != "{}.json".format(record.get("transaction_id")):
                raise ValueError("Journal filename does not match transaction_id.")
            validated = self.validate_record(record, expected_project_id)
            if canonical_json_bytes(validated) != journal_bytes:
                raise ValueError("Published journal is not canonical JSON.")
            if expected_record is not None and not self._strict_equal(
                validated,
                dict(expected_record),
            ):
                raise ValueError(
                    "Published journal does not match the transaction being published."
                )
            return validated
        except Exception as error:
            if isinstance(error, SceneJournalConflictError):
                raise
            raise SceneJournalConflictError(
                "Published journal is corrupt or conflicting; evidence was retained: "
                "{}".format(error)
            ) from error

    def _apply_record(
        self,
        project_directory: Path,
        record: Mapping[str, Any],
    ) -> None:
        project_id = record["project_id"]
        operation = record["operation"]
        target_index = record["target_index"]
        target_index_bytes = canonical_json_bytes(target_index)
        index_path = self.repository.scene_index_path(project_directory)
        current_index_bytes = self.repository.read_file_bytes_optional(
            index_path,
            self.repository.scenes_directory(project_directory),
        )
        self._require_prior_or_target(
            current_index_bytes,
            record["previous_index_sha256"],
            record["target_index_sha256"],
            "scene_index.json",
        )
        if (
            current_index_bytes is not None
            and _sha256(current_index_bytes) == record["previous_index_sha256"]
        ):
            try:
                previous_index = self.validator.validate_index(
                    strict_json_loads(
                        current_index_bytes,
                        "previous scene index",
                    ),
                    project_id,
                )
            except (ValueError, SceneValidationError) as error:
                raise SceneTransactionConflictError(
                    "Previous scene index is not valid: {}".format(error)
                ) from error
            if operation != "reorder":
                previous_entry = next(
                    (
                        item
                        for item in previous_index["scenes"]
                        if item["scene_id"] == record["scene_id"]
                    ),
                    None,
                )
                if (
                    previous_entry is not None
                    and previous_entry["scene_version"] != record["previous_version"]
                ):
                    raise SceneTransactionConflictError(
                        "Previous index scene version does not match the journal."
                    )
                if operation == "create" and previous_entry is not None:
                    raise SceneTransactionConflictError(
                        "Create transaction scene already exists in the previous index."
                    )
                if (
                    operation in ("update", "archive")
                    and previous_entry is None
                ):
                    raise SceneTransactionConflictError(
                        "Previous index does not contain the scene being mutated."
                    )

        if operation != "reorder":
            scene_id = record["scene_id"]
            target_scene_bytes = base64.b64decode(
                record["target_scene_bytes_b64"],
                validate=True,
            )
            scene = self.validator.validate_scene(
                record["target_scene"],
                project_id,
            )
            scene_directory = self.repository.scene_directory(
                project_directory,
                scene_id,
            )
            if operation == "create":
                if scene_directory.exists():
                    self.repository.verify_transaction_scene_directory(
                        project_directory,
                        scene_id,
                        scene.version,
                        target_scene_bytes,
                    )
                    self.repository.cleanup_empty_transaction_stage(
                        project_directory,
                        record["transaction_id"],
                    )
                else:
                    stage = self.repository.transaction_scene_staging_path(
                        project_directory,
                        record["transaction_id"],
                    )
                    if not stage.exists():
                        self.repository.prepare_transaction_scene(
                            project_directory,
                            record["transaction_id"],
                            scene_id,
                            scene.version,
                            target_scene_bytes,
                        )
                    self.repository.publish_transaction_scene(
                        project_directory,
                        record["transaction_id"],
                        scene_id,
                        scene.version,
                        target_scene_bytes,
                    )
            else:
                scenes_directory = self.repository.scenes_directory(
                    project_directory
                )
                if not scene_directory.is_dir():
                    raise SceneTransactionConflictError(
                        "Committed scene directory is missing or not a directory."
                    )
                self.repository.safe_path(scene_directory, scenes_directory)
                versions_directory = self.repository.safe_path(
                    scene_directory / "versions",
                    scene_directory,
                )
                if not versions_directory.is_dir():
                    raise SceneTransactionConflictError(
                        "Committed scene versions directory is missing."
                    )
                snapshot_path = self.repository.safe_path(
                    versions_directory / "{}.json".format(scene.version),
                    versions_directory,
                )

            scene_path = self.repository.scene_manifest(project_directory, scene_id)
            current_scene_bytes = self.repository.read_file_bytes_optional(
                scene_path,
                self.repository.scene_directory(project_directory, scene_id),
            )
            self._require_prior_or_target(
                current_scene_bytes,
                record["previous_scene_sha256"],
                record["target_scene_sha256"],
                "scene.json",
            )
            if (
                current_scene_bytes is not None
                and _sha256(current_scene_bytes)
                == record["previous_scene_sha256"]
            ):
                try:
                    previous_scene = self.validator.validate_scene(
                        strict_json_loads(
                            current_scene_bytes,
                            "previous scene manifest",
                        ),
                        project_id,
                    )
                except (ValueError, SceneValidationError) as error:
                    raise SceneTransactionConflictError(
                        "Previous scene manifest is not valid: {}".format(error)
                    ) from error
                if (
                    previous_scene.scene_id != scene_id
                    or previous_scene.version != record["previous_version"]
                ):
                    raise SceneTransactionConflictError(
                        "Previous scene identity or version does not match the journal."
                    )
            if operation != "create":
                snapshot_bytes = self.repository.read_file_bytes_optional(
                    snapshot_path,
                    versions_directory,
                )
                if snapshot_bytes is None:
                    self.repository.write_new_bytes(
                        snapshot_path,
                        versions_directory,
                        target_scene_bytes,
                    )
                elif _sha256(snapshot_bytes) != record["snapshot_sha256"]:
                    raise SceneTransactionConflictError(
                        "Historical scene snapshot conflicts with the committed "
                        "transaction: {}".format(snapshot_path)
                    )
            if current_scene_bytes is None:
                self.repository.write_new_bytes(
                    scene_path,
                    scene_path.parent,
                    target_scene_bytes,
                )
            elif _sha256(current_scene_bytes) != record["target_scene_sha256"]:
                self.repository.replace_bytes_if_hash(
                    scene_path,
                    scene_path.parent,
                    target_scene_bytes,
                    record["previous_scene_sha256"],
                )

        if operation == "reorder":
            self._verify_reorder_versions(
                project_directory,
                target_index,
                project_id,
            )

        if current_index_bytes is None:
            self.repository.write_new_bytes(
                index_path,
                index_path.parent,
                target_index_bytes,
            )
        elif _sha256(current_index_bytes) != record["target_index_sha256"]:
            self.repository.replace_bytes_if_hash(
                index_path,
                index_path.parent,
                target_index_bytes,
                record["previous_index_sha256"],
            )

    def _verify_and_remove_record(
        self,
        project_directory: Path,
        record: Mapping[str, Any],
    ) -> None:
        operation = record["operation"]
        index_path = self.repository.scene_index_path(project_directory)
        index_bytes = self.repository.read_file_bytes(
            index_path,
            self.repository.scenes_directory(project_directory),
        )
        if _sha256(index_bytes) != record["target_index_sha256"]:
            raise SceneTransactionConflictError(
                "Published scene index does not match the transaction target."
            )
        index = self.validator.validate_index(
            strict_json_loads(index_bytes, "published scene index"),
            record["project_id"],
        )

        if operation != "reorder":
            scene_id = record["scene_id"]
            target_scene_bytes = base64.b64decode(
                record["target_scene_bytes_b64"],
                validate=True,
            )
            scene_path = self.repository.scene_manifest(project_directory, scene_id)
            actual_scene_bytes = self.repository.read_file_bytes(
                scene_path,
                self.repository.scene_directory(project_directory, scene_id),
            )
            snapshot_path = self.repository.safe_path(
                self.repository.scene_directory(project_directory, scene_id)
                / "versions"
                / "{}.json".format(record["target_scene"]["version"]),
                self.repository.scene_directory(project_directory, scene_id)
                / "versions",
            )
            actual_snapshot_bytes = self.repository.read_file_bytes(
                snapshot_path,
                snapshot_path.parent,
            )
            if (
                actual_scene_bytes != target_scene_bytes
                or actual_snapshot_bytes != target_scene_bytes
                or _sha256(actual_scene_bytes) != record["target_scene_sha256"]
                or _sha256(actual_snapshot_bytes) != record["snapshot_sha256"]
            ):
                raise SceneTransactionConflictError(
                    "Scene manifest or historical snapshot does not match the "
                    "committed transaction."
                )
            scene = self.validator.validate_scene(
                strict_json_loads(actual_scene_bytes, "published scene manifest"),
                record["project_id"],
            )
            entry = next(
                (item for item in index["scenes"] if item["scene_id"] == scene.scene_id),
                None,
            )
            if entry is None or entry["scene_version"] != scene.version:
                raise SceneTransactionConflictError(
                    "Scene index does not match the published scene version."
                )
        else:
            self._verify_reorder_versions(project_directory, index, record["project_id"])

        journal_path = self.repository.transaction_path(
            project_directory,
            record["transaction_id"],
        )
        journal_info = journal_path.lstat()
        journal_bytes = self.repository.read_file_bytes(
            journal_path,
            self.repository.transaction_directory(project_directory),
            allow_hardlinks=True,
        )
        parsed = strict_json_loads(journal_bytes, "committed scene transaction")
        stored_record = self.validate_record(parsed, record["project_id"])
        if stored_record["record_sha256"] != record["record_sha256"]:
            raise SceneTransactionConflictError(
                "Committed journal changed before cleanup; it was retained."
            )
        self.repository.cleanup_transaction_temp_links(
            project_directory,
            journal_path,
            journal_bytes,
        )
        transaction_directory = self.repository.transaction_directory(
            project_directory
        )
        self.repository._verify_owned_file(
            journal_path,
            journal_info,
            transaction_directory,
        )
        if self.repository.read_file_bytes(
            journal_path,
            transaction_directory,
            allow_hardlinks=True,
        ) != journal_bytes:
            raise SceneTransactionConflictError(
                "Committed journal changed during cleanup; it was retained."
            )
        journal_path.unlink()

    def _verify_reorder_versions(
        self,
        project_directory: Path,
        index: Mapping[str, Any],
        project_id: str,
    ) -> None:
        indexed_ids = set()
        for entry in index["scenes"]:
            scene_id = entry["scene_id"]
            indexed_ids.add(scene_id)
            scene_data = self.repository.read_scene(project_directory, scene_id)
            scene = self.validator.validate_scene(scene_data, project_id)
            if scene.scene_id != scene_id or scene.version != entry["scene_version"]:
                raise SceneTransactionConflictError(
                    "Reorder target index conflicts with scene {}.".format(scene_id)
                )
            snapshot = self.repository.read_scene_version(
                project_directory,
                scene_id,
                scene.version,
            )
            snapshot_scene = self.validator.validate_scene(snapshot, project_id)
            if snapshot_scene.to_dict() != scene.to_dict():
                raise SceneTransactionConflictError(
                    "Reorder found a scene whose current version snapshot differs."
                )
        discovered = {
            path.name
            for path in self.repository.list_scene_directories(project_directory)
        }
        if indexed_ids != discovered:
            raise SceneTransactionConflictError(
                "Reorder target index does not cover exactly the project scenes."
            )

    @staticmethod
    def _require_prior_or_target(
        current_bytes: Optional[bytes],
        previous_hash: Optional[str],
        target_hash: str,
        label: str,
    ) -> None:
        if current_bytes is None:
            if previous_hash is None:
                return
            raise SceneTransactionConflictError(
                "{} is missing although the transaction requires a prior file."
                .format(label)
            )
        current_hash = _sha256(current_bytes)
        if current_hash not in (previous_hash, target_hash):
            raise SceneTransactionConflictError(
                "{} matches neither the recorded previous nor target state."
                .format(label)
            )

    @classmethod
    def _strict_equal(cls, left: Any, right: Any) -> bool:
        if type(left) is not type(right):
            return False
        if type(left) is dict:
            return (
                left.keys() == right.keys()
                and all(cls._strict_equal(left[key], right[key]) for key in left)
            )
        if type(left) is list:
            return len(left) == len(right) and all(
                cls._strict_equal(first, second)
                for first, second in zip(left, right)
            )
        return left == right
