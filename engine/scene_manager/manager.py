"""Project-bound scene lifecycle, ordering, and version management."""

import base64
import logging
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from engine.core.logger import get_logger
from engine.project_manager import (
    Project,
    ProjectArchivedError,
    ProjectManager,
)
from engine.project_manager.locking import ProjectLibraryLock
from engine.scene_manager.models import Scene
from engine.scene_manager.repository import SceneRepository, SceneStorageError
from engine.scene_manager.transactions import (
    SceneTransactionJournal,
    canonical_json_bytes,
    strict_json_loads,
)
from engine.scene_manager.validator import SceneValidationError, SceneValidator

_VERSION_PATTERN = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$"
)


class SceneManagerError(RuntimeError):
    """Base class for Scene Manager operation failures."""


class SceneNotFoundError(SceneManagerError):
    """Raised when a scene is not part of the requested project index."""


class SceneConflictError(SceneManagerError):
    """Raised when a scene mutation conflicts with its existing state."""


class SceneIntegrityError(SceneManagerError):
    """Raised when project scene data cannot be safely rebuilt or trusted."""

    def __init__(self, issues: Sequence[str]) -> None:
        self.issues = tuple(issues)
        super().__init__("Scene integrity check failed: {}".format("; ".join(issues)))


class SceneManager:
    """Manage metadata-only scenes inside existing Project Manager projects."""

    INITIAL_VERSION = "0.1.0"

    def __init__(
        self,
        project_manager: Optional[ProjectManager] = None,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.project_manager = (
            project_manager if project_manager is not None else ProjectManager()
        )
        self.root = self.project_manager.root
        self.projects_dir = self.project_manager.projects_dir
        schemas_directory = (
            Path(__file__).resolve().parents[2] / "config" / "schemas"
        )
        self.validator = SceneValidator(
            schemas_directory / "scene.schema.json",
            schemas_directory / "scene_index.schema.json",
            schemas_directory / "scene_index_v1.schema.json",
        )
        self.repository = SceneRepository(
            self.project_manager.repository,
            self.validator,
        )
        self.transactions = SceneTransactionJournal(
            self.repository,
            self.validator,
            schemas_directory / "scene_transaction.schema.json",
        )
        self.logger = (
            logger
            if logger is not None
            else get_logger(
                "fatimah_studio.scene_manager",
                log_directory=self.project_manager.path_manager.logs_dir,
            )
        )

    def recover_project(self, project_id: str) -> None:
        """Recover committed scene transactions, including for archived projects."""
        with ProjectLibraryLock(self.root, self.projects_dir):
            project = self.project_manager.get_project(project_id)
            project_directory = self._project_directory(project)
            self.transactions.recover_project(project_directory, project_id)
            self._ensure_index_v2(
                project_directory,
                project_id,
                allow_write=project.status != "archived",
            )

    def create_scene(
        self,
        project_id: str,
        name: str,
        description: str = "",
        settings: Optional[Mapping[str, Any]] = None,
        scene_id: Optional[str] = None,
    ) -> Scene:
        """Create and publish an initial scene record and immutable 0.1.0 snapshot."""
        selected_id = scene_id if scene_id is not None else str(uuid.uuid4())
        self.validator.validate_scene_id(selected_id)
        if settings is None:
            selected_settings: Dict[str, Any] = {}
        else:
            selected_settings = self.validator.validate_settings(settings)
        timestamp = self._utc_timestamp()
        data: Dict[str, Any] = {
            "scene_id": selected_id,
            "project_id": project_id,
            "name": name,
            "description": description,
            "created_at": timestamp,
            "updated_at": timestamp,
            "version": self.INITIAL_VERSION,
            "status": "active",
            "settings": selected_settings,
        }
        scene = self.validator.validate_scene(data, project_id)

        with ProjectLibraryLock(self.root, self.projects_dir):
            project = self.project_manager.get_project(project_id)
            project_directory = self._project_directory(project)
            self.transactions.recover_project(project_directory, project_id)
            index = self._ensure_index_v2(
                project_directory,
                project_id,
                allow_write=project.status != "archived",
            )
            project = self._require_active_project(project_id)
            project_directory = self._project_directory(project)
            if any(item["scene_id"] == selected_id for item in index["scenes"]):
                raise SceneConflictError(
                    "scene_id '{}' is already registered.".format(selected_id)
                )
            target = self.repository.scene_directory(project_directory, selected_id)
            if target.exists():
                raise SceneConflictError(
                    "Scene directory already exists and will not be replaced: "
                    "{}".format(selected_id)
                )

            previous_index_bytes = self._read_index_snapshot(
                project_directory,
                project_id,
                index,
            )
            updated_index = self._append_index(index, selected_id, scene.version)
            record = self.transactions.build_record(
                "create",
                project_id,
                selected_id,
                None,
                None,
                scene.to_dict(),
                updated_index,
                "scenes/{}/versions/{}.json".format(selected_id, scene.version),
                previous_index_bytes,
            )
            target_scene_bytes = base64.b64decode(
                record["target_scene_bytes_b64"],
                validate=True,
            )
            self.repository.prepare_transaction_scene(
                project_directory,
                record["transaction_id"],
                selected_id,
                scene.version,
                target_scene_bytes,
            )
            self.transactions.publish_and_apply(project_directory, record)

        self.logger.info(
            "Created scene %s in project %s.", scene.scene_id, project_id
        )
        return scene

    def list_scenes(
        self,
        project_id: str,
        include_archived: bool = False,
    ) -> List[Scene]:
        """List validated scenes in project order."""
        with ProjectLibraryLock(self.root, self.projects_dir):
            project = self.project_manager.get_project(project_id)
            project_directory = self._project_directory(project)
            self.transactions.recover_project(project_directory, project_id)
            index = self._ensure_index_v2(
                project_directory,
                project_id,
                allow_write=project.status != "archived",
            )
            scenes = []
            for entry in sorted(index["scenes"], key=lambda item: item["order"]):
                scene = self._read_indexed_scene(
                    project_directory,
                    project_id,
                    entry["scene_id"],
                )
                if include_archived or scene.status != "archived":
                    scenes.append(scene)
            return scenes

    def get_scene(self, project_id: str, scene_id: str) -> Scene:
        """Read one indexed scene after validating its project relationship."""
        self.validator.validate_scene_id(scene_id)
        with ProjectLibraryLock(self.root, self.projects_dir):
            project = self.project_manager.get_project(project_id)
            project_directory = self._project_directory(project)
            self.transactions.recover_project(project_directory, project_id)
            index = self._ensure_index_v2(
                project_directory,
                project_id,
                allow_write=project.status != "archived",
            )
            self._require_indexed(index, scene_id)
            return self._read_indexed_scene(
                project_directory,
                project_id,
                scene_id,
            )

    def get_scene_version(
        self,
        project_id: str,
        scene_id: str,
        version: str,
    ) -> Scene:
        """Read an immutable historical scene snapshot."""
        self.validator.validate_scene_id(scene_id)
        self._validate_version(version)
        with ProjectLibraryLock(self.root, self.projects_dir):
            project = self.project_manager.get_project(project_id)
            project_directory = self._project_directory(project)
            self.transactions.recover_project(project_directory, project_id)
            index = self._ensure_index_v2(
                project_directory,
                project_id,
                allow_write=project.status != "archived",
            )
            self._require_indexed(index, scene_id)
            data = self.repository.read_scene_version(
                project_directory,
                scene_id,
                version,
            )
            try:
                scene = self.validator.validate_scene(data, project_id)
            except SceneValidationError as error:
                raise SceneStorageError(
                    "Scene version {} is invalid: {}".format(version, error)
                ) from error
            if scene.scene_id != scene_id or scene.version != version:
                raise SceneStorageError(
                    "Scene version file identity does not match its path."
                )
            return scene

    def list_scene_versions(self, project_id: str, scene_id: str) -> List[str]:
        """Return validated immutable version identifiers for one scene."""
        self.validator.validate_scene_id(scene_id)
        with ProjectLibraryLock(self.root, self.projects_dir):
            project = self.project_manager.get_project(project_id)
            project_directory = self._project_directory(project)
            self.transactions.recover_project(project_directory, project_id)
            index = self._ensure_index_v2(
                project_directory,
                project_id,
                allow_write=project.status != "archived",
            )
            self._require_indexed(index, scene_id)
            versions = []
            for path in self.repository.list_version_paths(project_directory, scene_id):
                version = path.stem
                self._validate_version(version)
                snapshot = self.repository.read_scene_version(
                    project_directory,
                    scene_id,
                    version,
                )
                scene = self.validator.validate_scene(snapshot, project_id)
                if scene.scene_id != scene_id or scene.version != version:
                    raise SceneStorageError(
                        "Scene version file identity does not match its path: "
                        "{}".format(path)
                    )
                versions.append(version)
            return sorted(versions, key=self._version_key)

    def update_scene(
        self,
        project_id: str,
        scene_id: str,
        updates: Mapping[str, Any],
        expected_version: str,
    ) -> Scene:
        """Update editable scene fields and append a new immutable version."""
        return self._update_scene(
            project_id,
            scene_id,
            updates,
            expected_version,
            operation="update",
        )

    def archive_scene(
        self,
        project_id: str,
        scene_id: str,
        expected_version: str,
    ) -> Scene:
        """Archive a scene without deleting its metadata or historical versions."""
        return self._update_scene(
            project_id,
            scene_id,
            {},
            expected_version,
            operation="archive",
        )

    def reorder_scenes(
        self,
        project_id: str,
        scene_ids: Sequence[str],
    ) -> List[Scene]:
        """Set a complete project scene order without changing scene versions."""
        if isinstance(scene_ids, (str, bytes)):
            raise SceneValidationError("scene_ids must be a sequence of scene IDs.")
        selected_ids = list(scene_ids)
        for scene_id in selected_ids:
            self.validator.validate_scene_id(scene_id)
        if len(selected_ids) != len(set(selected_ids)):
            raise SceneValidationError("scene_ids must not contain duplicates.")

        with ProjectLibraryLock(self.root, self.projects_dir):
            project = self.project_manager.get_project(project_id)
            project_directory = self._project_directory(project)
            self.transactions.recover_project(project_directory, project_id)
            index = self._ensure_index_v2(
                project_directory,
                project_id,
                allow_write=project.status != "archived",
            )
            project = self._require_active_project(project_id)
            project_directory = self._project_directory(project)
            current_ids = {item["scene_id"] for item in index["scenes"]}
            if set(selected_ids) != current_ids:
                raise SceneValidationError(
                    "scene_ids must contain every indexed scene exactly once."
                )
            current_scenes = {
                scene_id: self._read_indexed_scene(
                    project_directory,
                    project_id,
                    scene_id,
                )
                for scene_id in current_ids
            }
            if selected_ids == [
                item["scene_id"]
                for item in sorted(index["scenes"], key=lambda item: item["order"])
            ]:
                return [current_scenes[scene_id] for scene_id in selected_ids]
            updated_index = {
                "schema_version": 2,
                "project_id": project_id,
                "updated_at": self._utc_timestamp(),
                "scenes": [
                    {
                        "scene_id": scene_id,
                        "scene_version": current_scenes[scene_id].version,
                        "order": order,
                    }
                    for order, scene_id in enumerate(selected_ids)
                ],
            }
            previous_index_bytes = self._read_index_snapshot(
                project_directory,
                project_id,
                index,
            )
            record = self.transactions.build_record(
                "reorder",
                project_id,
                None,
                None,
                None,
                None,
                updated_index,
                None,
                previous_index_bytes,
            )
            self.transactions.publish_and_apply(project_directory, record)
            return [current_scenes[scene_id] for scene_id in selected_ids]

    def check_integrity(self, project_id: str) -> Tuple[str, ...]:
        """Report scene index, manifest, and immutable snapshot integrity issues."""
        with ProjectLibraryLock(self.root, self.projects_dir):
            project = self.project_manager.get_project(project_id)
            project_directory = self._project_directory(project)
            try:
                self.transactions.recover_project(project_directory, project_id)
                index = self._ensure_index_v2(
                    project_directory,
                    project_id,
                    allow_write=project.status != "archived",
                )
            except (SceneStorageError, SceneIntegrityError) as error:
                return (str(error),)
            issues: List[str] = []
            try:
                index = self.validator.validate_index(index, project_id)
            except SceneValidationError as error:
                issues.append(str(error))

            indexed_ids = (
                {item["scene_id"] for item in index["scenes"]}
                if index is not None
                else set()
            )
            discovered_ids = set()
            for directory in self.repository.list_scene_directories(project_directory):
                scene_id = directory.name
                try:
                    self.validator.validate_scene_id(scene_id)
                except SceneValidationError as error:
                    issues.append(
                        "Unexpected entry in scenes directory {}: {}".format(
                            directory.name, error
                        )
                    )
                    continue
                discovered_ids.add(scene_id)
                try:
                    scene = self._read_scene_data(
                        project_directory,
                        project_id,
                        scene_id,
                    )
                    if scene_id not in indexed_ids:
                        issues.append(
                            "Scene {} exists but is missing from scene_index.json."
                            .format(scene_id)
                        )
                    self._check_scene_versions(
                        project_directory,
                        project_id,
                        scene,
                        issues,
                    )
                except (SceneStorageError, SceneValidationError) as error:
                    issues.append("Scene {}: {}".format(scene_id, error))

            for scene_id in sorted(indexed_ids.difference(discovered_ids)):
                issues.append(
                    "Scene index references missing scene directory {}.".format(
                        scene_id
                    )
                )
            staging_root = self.repository.safe_path(
                self.repository.scenes_directory(project_directory) / ".staging",
                self.repository.scenes_directory(project_directory),
            )
            if staging_root.exists() and any(staging_root.iterdir()):
                issues.append("Unpublished scene staging entries require review.")
            return tuple(issues)

    def rebuild_index(
        self,
        project_id: str,
        scene_order: Optional[Sequence[str]] = None,
    ) -> List[Scene]:
        """Rebuild the index while preserving provable or caller-supplied order."""
        selected_order = None if scene_order is None else list(scene_order)
        if isinstance(scene_order, (str, bytes)):
            raise SceneValidationError("scene_order must be a sequence of scene IDs.")
        if selected_order is not None:
            for scene_id in selected_order:
                self.validator.validate_scene_id(scene_id)
            if len(selected_order) != len(set(selected_order)):
                raise SceneValidationError("scene_order must not contain duplicates.")

        with ProjectLibraryLock(self.root, self.projects_dir):
            project = self.project_manager.get_project(project_id)
            project_directory = self._project_directory(project)
            self.transactions.recover_project(project_directory, project_id)
            project = self._require_active_project(project_id)
            project_directory = self._project_directory(project)
            index_path = self.repository.scene_index_path(project_directory)
            previous_bytes = self.repository.read_file_bytes_optional(
                index_path,
                self.repository.scenes_directory(project_directory),
            )
            previous_index = None
            previous_error = None
            if previous_bytes is not None:
                try:
                    previous_data = strict_json_loads(
                        previous_bytes,
                        "scene index",
                    )
                    try:
                        previous_index = self.validator.validate_index(
                            previous_data,
                            project_id,
                        )
                    except SceneValidationError:
                        previous_index = self.validator.validate_legacy_index(
                            previous_data,
                            project_id,
                        )
                except (ValueError, SceneValidationError) as error:
                    previous_error = error

            previous_orders = (
                {
                    item["scene_id"]: item["order"]
                    for item in previous_index["scenes"]
                }
                if previous_index is not None
                else {}
            )
            scenes = []
            issues = []
            discovered_ids = set()
            for directory in self.repository.list_scene_directories(project_directory):
                scene_id = directory.name
                try:
                    self.validator.validate_scene_id(scene_id)
                    discovered_ids.add(scene_id)
                    scene = self._read_scene_data(
                        project_directory,
                        project_id,
                        scene_id,
                    )
                    self._check_scene_versions(
                        project_directory,
                        project_id,
                        scene,
                        issues,
                    )
                    scenes.append(scene)
                except (SceneStorageError, SceneValidationError) as error:
                    issues.append("Scene {}: {}".format(scene_id, error))

            if previous_index is not None:
                for missing_id in sorted(
                    set(previous_orders).difference(discovered_ids)
                ):
                    issues.append(
                        "Scene index references missing scene directory {}.".format(
                            missing_id
                        )
                    )

            staging_root = self.repository.safe_path(
                self.repository.scenes_directory(project_directory) / ".staging",
                self.repository.scenes_directory(project_directory),
            )
            if staging_root.exists() and any(staging_root.iterdir()):
                self.logger.warning(
                    "Unpublished scene staging entries are retained and ignored "
                    "during index rebuilding: %s",
                    staging_root,
                )
            if issues:
                raise SceneIntegrityError(issues)

            if selected_order is not None:
                if set(selected_order) != discovered_ids:
                    raise SceneIntegrityError(
                        ["Explicit scene_order must contain every scene exactly once."]
                    )
                scenes_by_id = {scene.scene_id: scene for scene in scenes}
                scenes = [scenes_by_id[scene_id] for scene_id in selected_order]
            elif previous_index is not None and set(previous_orders) == discovered_ids:
                scenes.sort(key=lambda scene: previous_orders[scene.scene_id])
            elif scenes:
                raise SceneIntegrityError(
                    [
                        "The previous scene order cannot be proven{}; supply an "
                        "explicit complete order before rebuilding.".format(
                            ": {}".format(previous_error)
                            if previous_error is not None
                            else ""
                        )
                    ]
                )
            else:
                scenes = []
            index = {
                "schema_version": 2,
                "project_id": project_id,
                "updated_at": self._utc_timestamp(),
                "scenes": [
                    {
                        "scene_id": scene.scene_id,
                        "scene_version": scene.version,
                        "order": order,
                    }
                    for order, scene in enumerate(scenes)
                ],
            }
            try:
                index = self.validator.validate_index(index, project_id)
            except SceneValidationError as error:
                raise SceneIntegrityError([str(error)]) from error
            if previous_bytes is None:
                self.repository.write_new_bytes(
                    index_path,
                    self.repository.scenes_directory(project_directory),
                    canonical_json_bytes(index),
                )
            else:
                from engine.scene_manager.transactions import _sha256

                self.repository.replace_bytes_if_hash(
                    index_path,
                    self.repository.scenes_directory(project_directory),
                    canonical_json_bytes(index),
                    _sha256(previous_bytes),
                )
            verified = self.repository.read_index(project_directory, project_id)
            if verified != index:
                raise SceneIntegrityError(
                    ["Rebuilt scene index failed its read-back verification."]
                )
            return scenes

    def _update_scene(
        self,
        project_id: str,
        scene_id: str,
        updates: Mapping[str, Any],
        expected_version: str,
        operation: str,
    ) -> Scene:
        self.validator.validate_scene_id(scene_id)
        self._validate_version(expected_version)
        if not isinstance(updates, Mapping):
            raise SceneValidationError("Scene updates must be a mapping.")
        allowed_updates = {"name", "description", "settings"}
        unexpected = set(updates).difference(allowed_updates)
        if unexpected:
            raise SceneValidationError(
                "Unsupported scene update field(s): {}".format(
                    ", ".join(sorted(str(item) for item in unexpected))
                )
            )

        with ProjectLibraryLock(self.root, self.projects_dir):
            project = self.project_manager.get_project(project_id)
            project_directory = self._project_directory(project)
            self.transactions.recover_project(project_directory, project_id)
            index = self._ensure_index_v2(
                project_directory,
                project_id,
                allow_write=project.status != "archived",
            )
            project = self._require_active_project(project_id)
            project_directory = self._project_directory(project)
            self._require_indexed(index, scene_id)
            current = self._read_indexed_scene(
                project_directory,
                project_id,
                scene_id,
            )
            if current.status == "archived":
                raise SceneConflictError(
                    "Archived scene '{}' cannot be modified.".format(scene_id)
                )
            if current.version != expected_version:
                raise SceneConflictError(
                    "Scene version conflict: expected {}, found {}.".format(
                        expected_version,
                        current.version,
                    )
                )
            data = current.to_dict()
            data.update(dict(updates))
            if "settings" in updates:
                settings_updates = self.validator.validate_settings(updates["settings"])
                merged_settings = dict(current.settings)
                merged_settings.update(settings_updates)
                data["settings"] = merged_settings
            if operation == "archive":
                data["status"] = "archived"
            data["updated_at"] = self._utc_timestamp()
            data["version"] = self._next_version(current.version)
            updated = self.validator.validate_scene(data, project_id)
            previous_scene_bytes = self._read_scene_snapshot(
                project_directory,
                project_id,
                scene_id,
                current,
            )
            previous_index_bytes = self._read_index_snapshot(
                project_directory,
                project_id,
                index,
            )
            target_index = dict(index)
            target_index["updated_at"] = self._utc_timestamp()
            target_index["scenes"] = [
                dict(item, scene_version=updated.version)
                if item["scene_id"] == scene_id
                else dict(item)
                for item in index["scenes"]
            ]
            target_index = self.validator.validate_index(target_index, project_id)
            record = self.transactions.build_record(
                operation,
                project_id,
                scene_id,
                previous_scene_bytes,
                current.version,
                updated.to_dict(),
                target_index,
                "scenes/{}/versions/{}.json".format(scene_id, updated.version),
                previous_index_bytes,
            )
            self.transactions.publish_and_apply(project_directory, record)
        self.logger.info(
            "%s scene %s in project %s.",
            "Archived" if operation == "archive" else "Updated",
            scene_id,
            project_id,
        )
        return updated

    def _require_active_project(self, project_id: str) -> Project:
        project = self.project_manager.get_project(project_id)
        if project.status == "archived":
            raise ProjectArchivedError(
                "Archived project '{}' is read-only.".format(project_id)
            )
        return project

    def _ensure_index_v2(
        self,
        project_directory: Path,
        project_id: str,
        allow_write: bool,
    ) -> Dict[str, Any]:
        index_path = self.repository.scene_index_path(project_directory)
        scenes_directory = self.repository.scenes_directory(project_directory)
        raw = self.repository.read_file_bytes_optional(index_path, scenes_directory)
        if raw is None:
            if self.repository.list_scene_directories(project_directory):
                raise SceneIntegrityError(
                    [
                        "scene_index.json is missing; scene order cannot be "
                        "proven. Rebuild with an explicit scene_order."
                    ]
                )
            return self.repository.read_index(project_directory, project_id)

        try:
            data = strict_json_loads(raw, "scene_index.json")
        except (ValueError, UnicodeError) as error:
            raise SceneIntegrityError(
                ["scene_index.json is present but corrupt: {}".format(error)]
            ) from error

        if type(data) is not dict:
            raise SceneIntegrityError(
                ["scene_index.json must contain a JSON object."]
            )
        if data.get("schema_version") == 2:
            try:
                index = self.validator.validate_index(data, project_id)
                self._verify_index_scene_versions(
                    project_directory,
                    project_id,
                    index,
                )
            except (SceneValidationError, SceneStorageError) as error:
                raise SceneIntegrityError([str(error)]) from error
            return index

        try:
            legacy = self.validator.validate_legacy_index(data, project_id)
        except SceneValidationError as error:
            raise SceneIntegrityError(
                [
                    "scene_index.json is neither a valid v2 index nor a supported "
                    "legacy index: {}".format(error)
                ]
            ) from error

        scenes_by_id: Dict[str, Scene] = {}
        issues: List[str] = []
        for directory in self.repository.list_scene_directories(project_directory):
            scene_id = directory.name
            try:
                self.validator.validate_scene_id(scene_id)
                scene = self._read_scene_data(
                    project_directory,
                    project_id,
                    scene_id,
                )
                self._check_scene_versions(
                    project_directory,
                    project_id,
                    scene,
                    issues,
                )
                scenes_by_id[scene_id] = scene
            except (SceneValidationError, SceneStorageError) as error:
                issues.append("Scene {}: {}".format(scene_id, error))

        old_ids = {item["scene_id"] for item in legacy["scenes"]}
        if old_ids != set(scenes_by_id):
            issues.append(
                "Legacy index does not cover exactly the discovered scene "
                "directories; its order cannot be trusted."
            )
        if issues:
            raise SceneIntegrityError(issues)

        ordered_entries = sorted(legacy["scenes"], key=lambda item: item["order"])
        migrated = {
            "schema_version": 2,
            "project_id": project_id,
            "updated_at": legacy["updated_at"],
            "scenes": [
                {
                    "scene_id": item["scene_id"],
                    "scene_version": scenes_by_id[item["scene_id"]].version,
                    "order": item["order"],
                }
                for item in ordered_entries
            ],
        }
        migrated = self.validator.validate_index(migrated, project_id)
        if not allow_write:
            return migrated
        from engine.scene_manager.transactions import _sha256

        self.repository.replace_bytes_if_hash(
            index_path,
            scenes_directory,
            canonical_json_bytes(migrated),
            _sha256(raw),
        )
        verified = self.repository.read_index(project_directory, project_id)
        self._verify_index_scene_versions(
            project_directory,
            project_id,
            verified,
        )
        if verified != migrated:
            raise SceneIntegrityError(
                ["Legacy scene index migration failed read-back verification."]
            )
        return verified

    def _verify_index_scene_versions(
        self,
        project_directory: Path,
        project_id: str,
        index: Mapping[str, Any],
    ) -> None:
        entries = {item["scene_id"]: item for item in index["scenes"]}
        directories = self.repository.list_scene_directories(project_directory)
        discovered_ids = {path.name for path in directories}
        if set(entries) != discovered_ids:
            raise SceneIntegrityError(
                ["Scene index must contain exactly the discovered scene directories."]
            )
        for scene_id, entry in entries.items():
            scene = self._read_scene_data(
                project_directory,
                project_id,
                scene_id,
            )
            if scene.version != entry["scene_version"]:
                raise SceneIntegrityError(
                    "Scene index version does not match scene {}.".format(scene_id)
                )

    def _read_index_snapshot(
        self,
        project_directory: Path,
        project_id: str,
        expected_index: Mapping[str, Any],
    ) -> Optional[bytes]:
        path = self.repository.scene_index_path(project_directory)
        raw = self.repository.read_file_bytes_optional(
            path,
            self.repository.scenes_directory(project_directory),
        )
        if raw is None:
            if expected_index["scenes"]:
                raise SceneIntegrityError(
                    ["Scene index disappeared while preparing a transaction."]
                )
            return None
        try:
            parsed = strict_json_loads(raw, "scene_index.json")
            validated = self.validator.validate_index(parsed, project_id)
        except (ValueError, SceneValidationError) as error:
            raise SceneIntegrityError(
                ["Scene index changed or became invalid before transaction: {}".format(error)]
            ) from error
        if canonical_json_bytes(validated) != canonical_json_bytes(expected_index):
            raise SceneIntegrityError(
                ["Scene index changed while preparing a transaction."]
            )
        return raw

    def _read_scene_snapshot(
        self,
        project_directory: Path,
        project_id: str,
        scene_id: str,
        expected_scene: Scene,
    ) -> bytes:
        path = self.repository.scene_manifest(project_directory, scene_id)
        raw = self.repository.read_file_bytes(
            path,
            self.repository.scene_directory(project_directory, scene_id),
        )
        try:
            parsed = strict_json_loads(raw, "scene.json")
            validated = self.validator.validate_scene(parsed, project_id)
        except (ValueError, SceneValidationError) as error:
            raise SceneIntegrityError(
                ["Scene changed or became invalid before transaction: {}".format(error)]
            ) from error
        if (
            validated.scene_id != scene_id
            or canonical_json_bytes(validated.to_dict())
            != canonical_json_bytes(expected_scene.to_dict())
        ):
            raise SceneIntegrityError(
                ["Scene changed while preparing a transaction."]
            )
        return raw

    def _project_directory(self, project: Project) -> Path:
        return self.project_manager.repository.project_directory(
            project.project_id,
            project.production_type,
        )

    def _read_indexed_scene(
        self,
        project_directory: Path,
        project_id: str,
        scene_id: str,
    ) -> Scene:
        data = self.repository.read_scene(project_directory, scene_id)
        try:
            scene = self.validator.validate_scene(data, project_id)
        except SceneValidationError as error:
            raise SceneStorageError(
                "Scene {} is invalid: {}".format(scene_id, error)
            ) from error
        if scene.scene_id != scene_id:
            raise SceneStorageError(
                "Scene manifest identity does not match its directory."
            )
        return scene

    def _read_scene_data(
        self,
        project_directory: Path,
        project_id: str,
        scene_id: str,
    ) -> Scene:
        data = self.repository.read_scene(project_directory, scene_id)
        try:
            scene = self.validator.validate_scene(data, project_id)
        except SceneValidationError as error:
            raise SceneStorageError(
                "Scene {} is invalid: {}".format(scene_id, error)
            ) from error
        if scene.scene_id != scene_id:
            raise SceneStorageError(
                "Scene manifest identity does not match its directory."
            )
        return scene

    def _require_indexed(self, index: Mapping[str, Any], scene_id: str) -> None:
        if not any(item["scene_id"] == scene_id for item in index["scenes"]):
            raise SceneNotFoundError(
                "Scene '{}' is not registered in this project.".format(scene_id)
            )

    def _append_index(
        self,
        index: Mapping[str, Any],
        scene_id: str,
        scene_version: str,
    ) -> Dict[str, Any]:
        scenes = sorted(index["scenes"], key=lambda item: item["order"])
        scenes.append(
            {
                "scene_id": scene_id,
                "scene_version": scene_version,
                "order": len(scenes),
            }
        )
        updated = {
            "schema_version": 2,
            "project_id": index["project_id"],
            "updated_at": self._utc_timestamp(),
            "scenes": scenes,
        }
        return self.validator.validate_index(updated, index["project_id"])

    def _check_scene_versions(
        self,
        project_directory: Path,
        project_id: str,
        scene: Scene,
        issues: List[str],
    ) -> None:
        versions = set()
        try:
            version_paths = self.repository.list_version_paths(
                project_directory,
                scene.scene_id,
            )
        except SceneStorageError as error:
            issues.append("Scene {}: {}".format(scene.scene_id, error))
            return
        for path in version_paths:
            version = path.stem
            try:
                self._validate_version(version)
                snapshot = self.repository.read_scene_version(
                    project_directory,
                    scene.scene_id,
                    version,
                )
                snapshot_scene = self.validator.validate_scene(snapshot, project_id)
                if (
                    snapshot_scene.scene_id != scene.scene_id
                    or snapshot_scene.version != version
                ):
                    raise SceneStorageError(
                        "Version snapshot identity does not match its path."
                    )
                if version == scene.version and snapshot_scene.to_dict() != scene.to_dict():
                    raise SceneStorageError(
                        "Current scene manifest differs from its immutable snapshot."
                    )
                versions.add(version)
            except (SceneStorageError, SceneValidationError) as error:
                issues.append(
                    "Scene {} version {}: {}".format(scene.scene_id, version, error)
                )
        if scene.version not in versions:
            issues.append(
                "Scene {} current version {} has no immutable snapshot.".format(
                    scene.scene_id, scene.version
                )
            )

    @staticmethod
    def _utc_timestamp() -> str:
        return (
            datetime.now(timezone.utc)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )

    @staticmethod
    def _validate_version(version: str) -> None:
        if not isinstance(version, str) or _VERSION_PATTERN.fullmatch(version) is None:
            raise SceneValidationError(
                "Scene version must use strict semantic version syntax."
            )

    @staticmethod
    def _version_key(version: str) -> Tuple[int, int, int]:
        return tuple(int(part) for part in version.split("."))

    @classmethod
    def _next_version(cls, version: str) -> str:
        cls._validate_version(version)
        major, minor, patch = cls._version_key(version)
        return "{}.{}.{}".format(major, minor, patch + 1)
