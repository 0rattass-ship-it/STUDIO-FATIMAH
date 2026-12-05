"""Project lifecycle, pinned asset references, and isolated local overrides."""

import logging
import os
import re
import uuid
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple, Union

from engine.asset_manager import AssetManager, AssetManagerError
from engine.asset_manager.locking import AssetLibraryLock
from engine.asset_manager.models import Asset
from engine.core.config_loader import load_json
from engine.core.logger import get_logger
from engine.core.path_manager import PathManager
from engine.project_manager.locking import ProjectLibraryLock
from engine.project_manager.models import (
    LocalOverride,
    Project,
    ProjectAsset,
    PROJECT_FOLDERS,
    PRODUCTION_TYPES,
)
from engine.project_manager.repository import ProjectRepository, ProjectStorageError
from engine.project_manager.validator import (
    ProjectValidationError,
    ProjectValidator,
)

PathInput = Union[str, Path]
_PROJECT_ID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)


class ProjectManagerError(RuntimeError):
    """Base class for project lifecycle errors."""


class DuplicateProjectIdError(ProjectManagerError):
    """Raised when a project_id is already used in either production root."""


class ProjectNotFoundError(ProjectManagerError):
    """Raised when a requested project does not exist."""


class ProjectConflictError(ProjectManagerError):
    """Raised when an operation conflicts with current project state."""


class ProjectArchivedError(ProjectConflictError):
    """Raised when a write is attempted against an archived project."""


class ProjectAssetError(ProjectManagerError):
    """Raised when an asset reference cannot be validated or changed."""


class ProjectIntegrityError(ProjectManagerError):
    """Raised when project integrity checks find one or more issues."""

    def __init__(self, issues: List[str]) -> None:
        self.issues = tuple(issues)
        super().__init__("Project integrity check failed: {}".format("; ".join(issues)))


class ProjectManager:
    """Manage production projects without starting Blender or editing assets."""

    PROJECT_VERSION = "0.1.0"

    def __init__(
        self,
        path_manager: Optional[PathManager] = None,
        asset_manager: Optional[AssetManager] = None,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        if path_manager is None:
            root = PathManager.discover_root()
            paths_path = root / "config" / "settings" / "paths.json"
            path_config = load_json(paths_path, dict)
            path_manager = PathManager(path_config, root=root)
        path_manager.validate_paths()

        self.path_manager = path_manager
        self.root = path_manager.root
        self.projects_dir = path_manager.projects_dir
        self.asset_library = path_manager.asset_library_dir
        schema_path = (
            Path(__file__).resolve().parents[2]
            / "config"
            / "schemas"
            / "project.schema.json"
        )
        self.validator = ProjectValidator(schema_path)
        self.repository = ProjectRepository(self.root, self.projects_dir)
        self.asset_manager = (
            asset_manager
            if asset_manager is not None
            else AssetManager(path_manager=path_manager)
        )
        self.logger = (
            logger
            if logger is not None
            else get_logger(
                "fatimah_studio.project_manager",
                log_directory=path_manager.logs_dir,
            )
        )
        self.active_project_id: Optional[str] = None

    def create_project(
        self,
        name: str,
        production_type: str,
        description: str = "",
        project_id: Optional[str] = None,
        production_settings: Optional[Mapping[str, Any]] = None,
    ) -> Project:
        """Create and atomically publish a complete project directory."""
        selected_id = project_id if project_id is not None else str(uuid.uuid4())
        self._validate_project_id(selected_id)
        if production_type not in PRODUCTION_TYPES:
            raise ProjectValidationError(
                "Unsupported production type: {}".format(production_type)
            )
        if production_settings is None:
            settings: Dict[str, Any] = {}
        elif isinstance(production_settings, Mapping):
            settings = dict(production_settings)
        else:
            raise ProjectValidationError(
                "production_settings must be a mapping."
            )
        timestamp = self._utc_timestamp()
        data: Dict[str, Any] = {
            "project_id": selected_id,
            "name": name,
            "production_type": production_type,
            "description": description,
            "created_at": timestamp,
            "updated_at": timestamp,
            "project_version": self.PROJECT_VERSION,
            "production_settings": settings,
            "status": "active",
            "assets": [],
            "local_overrides": [],
        }
        project = self.validator.validate(data)

        with ProjectLibraryLock(self.root, self.projects_dir):
            existing = self._read_catalog()
            if any(item.project_id == selected_id for item in existing):
                raise DuplicateProjectIdError(
                    "project_id '{}' is already registered.".format(selected_id)
                )
            staged = self.repository.prepare_project(project.to_dict())
            try:
                self.repository.publish_project(
                    staged,
                    selected_id,
                    production_type,
                )
            except (ProjectStorageError, OSError) as error:
                if staged.path.exists():
                    self.repository.cleanup_staged_project(staged)
                if isinstance(error, OSError):
                    raise ProjectStorageError(
                        "Could not publish project {}: {}".format(
                            selected_id, error
                        )
                    ) from error
                raise

        self.logger.info(
            "Created project %s (%s).",
            project.project_id,
            project.production_type,
        )
        return project

    def get_project(self, project_id: str) -> Project:
        """Read a project manifest by its globally unique identifier."""
        self._validate_project_id(project_id)
        projects = self._read_catalog()
        matches = [project for project in projects if project.project_id == project_id]
        if not matches:
            raise ProjectNotFoundError(
                "Project '{}' does not exist.".format(project_id)
            )
        if len(matches) > 1:
            raise ProjectIntegrityError(
                ["project_id '{}' appears more than once.".format(project_id)]
            )
        return matches[0]

    def search_projects(
        self,
        query: Optional[str] = None,
        production_type: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Project]:
        """Search validated manifests by text and optional production filters."""
        if production_type is not None and production_type not in PRODUCTION_TYPES:
            raise ProjectValidationError(
                "Unsupported production type: {}".format(production_type)
            )
        if status is not None and status not in ("active", "archived"):
            raise ProjectValidationError("Unsupported project status: {}".format(status))
        needle = query.casefold().strip() if query else ""
        results = []
        for project in self._read_catalog():
            if production_type is not None and project.production_type != production_type:
                continue
            if status is not None and project.status != status:
                continue
            searchable = " ".join(
                (project.project_id, project.name, project.description)
            ).casefold()
            if needle and needle not in searchable:
                continue
            results.append(project)
        return results

    def update_production_settings(
        self,
        project_id: str,
        updates: Mapping[str, Any],
    ) -> Project:
        """Merge settings into an active project under the project catalog lock."""
        if not isinstance(updates, Mapping):
            raise ProjectValidationError("Settings updates must be a mapping.")
        with ProjectLibraryLock(self.root, self.projects_dir):
            project = self._require_active_project(project_id)
            settings = dict(project.production_settings)
            settings.update(dict(updates))
            return self._persist(
                replace(
                    project,
                    production_settings=settings,
                    updated_at=self._utc_timestamp(),
                )
            )

    def add_asset_reference(
        self,
        project_id: str,
        asset_id: str,
        version: str,
    ) -> Project:
        """Pin an exact existing Asset Manager version to an active project."""
        with self._asset_then_project_lock():
            project = self._require_active_project(project_id)
            self._validate_asset_version(asset_id, version)
            if any(item.asset_id == asset_id for item in project.assets):
                raise ProjectConflictError(
                    "Asset '{}' is already pinned; use change_asset_version().".format(
                        asset_id
                    )
                )
            return self._persist(
                replace(
                    project,
                    assets=project.assets + (ProjectAsset(asset_id, version),),
                    updated_at=self._utc_timestamp(),
                )
            )

    def change_asset_version(
        self,
        project_id: str,
        asset_id: str,
        expected_version: str,
        new_version: str,
    ) -> Project:
        """Explicitly change one pinned version using an expected-current guard."""
        with self._asset_then_project_lock():
            project = self._require_active_project(project_id)
            matching = [
                item for item in project.assets if item.asset_id == asset_id
            ]
            if not matching:
                raise ProjectAssetError(
                    "Asset '{}' is not pinned in this project.".format(asset_id)
                )
            current = matching[0]
            if current.version != expected_version:
                raise ProjectConflictError(
                    "Pinned version changed; expected {}, found {}.".format(
                        expected_version, current.version
                    )
                )
            self._validate_asset_version(asset_id, new_version)
            assets = tuple(
                ProjectAsset(item.asset_id, new_version)
                if item.asset_id == asset_id
                else item
                for item in project.assets
            )
            return self._persist(
                replace(
                    project,
                    assets=assets,
                    updated_at=self._utc_timestamp(),
                )
            )

    def create_local_override(
        self,
        project_id: str,
        source_asset_id: str,
        source_version: str,
        override_id: Optional[str] = None,
    ) -> LocalOverride:
        """Copy a pinned asset payload and record verified source provenance."""
        selected_override_id = override_id or str(uuid.uuid4())
        self._validate_project_id(selected_override_id)
        staged = None
        published_directory: Optional[Path] = None
        published_directory_info: Optional[os.stat_result] = None
        committed = False

        with self._asset_then_project_lock():
            project = self._require_active_project(project_id)
            if any(
                item.override_id == selected_override_id
                for item in project.local_overrides
            ):
                raise ProjectConflictError(
                    "override_id '{}' is already registered.".format(
                        selected_override_id
                    )
                )
            self._require_pinned_version(
                project, source_asset_id, source_version
            )
            asset = self._validate_asset_version(source_asset_id, source_version)
            source_version_directory = (
                self.asset_library
                / asset.category
                / asset.asset_id
                / "versions"
                / asset.version
            )
            source_files_directory = source_version_directory / "files"
            source_path = self.repository.safe_path(
                self.root / Path(asset.file_path),
                source_files_directory,
            )
            filename = source_path.name
            self.validator.validate_original_filename(filename)
            project_directory = self.repository.project_directory(
                project.project_id, project.production_type
            )
            override_directory = (
                project_directory / "local_overrides" / selected_override_id
            )
            override_directory = self.repository.safe_path(
                override_directory,
                project_directory / "local_overrides",
            )
            if override_directory.exists():
                raise ProjectConflictError(
                    "Override destination already exists and will not be replaced: "
                    "{}".format(override_directory)
                )

            staged = self.repository.create_override_staging(
                project_directory,
                filename,
            )
            try:
                if staged.file_info is None:
                    raise ProjectStorageError(
                        "Local override staging file has no verified identity."
                    )
                source_hash, override_hash, source_info, copied_info = (
                    self.repository.copy_and_verify_source(
                        source_path,
                        source_files_directory,
                        staged.file_path,
                        staged.directory,
                        staged.file_info,
                    )
                )
                staged.file_info = copied_info
                reread_source_hash, reread_source_info = self.repository.sha256_file(
                    source_path, source_files_directory
                )
                if (
                    source_hash != reread_source_hash
                    or not self.repository._same_snapshot(
                        source_info, reread_source_info
                    )
                ):
                    raise ProjectStorageError(
                        "Source identity or SHA-256 changed before override commit."
                    )

                source_relative_path = source_path.relative_to(self.root).as_posix()
                record = LocalOverride(
                    override_id=selected_override_id,
                    source_asset_id=source_asset_id,
                    source_version=source_version,
                    original_filename=filename,
                    source_path=source_relative_path,
                    file_path="local_overrides/{}/{}".format(
                        selected_override_id, filename
                    ),
                    created_at=self._utc_timestamp(),
                    source_sha256=source_hash,
                    override_sha256=override_hash,
                )
                updated_project = replace(
                    project,
                    local_overrides=project.local_overrides + (record,),
                    updated_at=self._utc_timestamp(),
                )
                self.validator.validate(updated_project.to_dict())

                published_directory = self.repository.publish_override(
                    staged,
                    project_directory,
                    selected_override_id,
                    filename,
                )
                published_directory_info = staged.directory_info
                final_path = published_directory / filename
                final_hash, final_info = self.repository.sha256_file(
                    final_path, published_directory
                )
                final_source_hash, final_source_info = self.repository.sha256_file(
                    source_path, source_files_directory
                )
                if (
                    final_hash != override_hash
                    or final_source_hash != source_hash
                    or not os.path.samestat(copied_info, final_info)
                    or not self.repository._same_snapshot(
                        source_info, final_source_info
                    )
                ):
                    raise ProjectStorageError(
                        "Source or override changed before project manifest commit."
                    )
                self._persist(updated_project)
                committed = True
            except (
                ProjectManagerError,
                ProjectStorageError,
                ProjectValidationError,
                OSError,
                ValueError,
            ) as error:
                if published_directory is not None and not committed:
                    if staged is None or staged.file_info is None:
                        raise ProjectStorageError(
                            "Cannot safely clean a published override without its "
                            "verified file identity."
                        ) from error
                    self.repository.cleanup_published_override(
                        project_directory,
                        selected_override_id,
                        filename,
                        published_directory_info or staged.directory_info,
                        staged.file_info,
                    )
                elif staged is not None and staged.directory.exists():
                    self.repository.cleanup_staged_override(staged)
                if isinstance(error, (OSError, ValueError)) and not isinstance(
                    error, ProjectValidationError
                ):
                    raise ProjectStorageError(
                        "Could not complete local override transaction: {}".format(
                            error
                        )
                    ) from error
                raise

        self.logger.info(
            "Created local override %s from asset %s version %s.",
            record.override_id,
            record.source_asset_id,
            record.source_version,
        )
        return record

    def accept_local_override_edit(
        self,
        project_id: str,
        override_id: str,
    ) -> LocalOverride:
        """Explicitly accept local payload edits without changing source provenance."""
        with self._asset_then_project_lock():
            project = self._require_active_project(project_id)
            override = self._get_override(project, override_id)
            asset = self._validate_asset_version(
                override.source_asset_id,
                override.source_version,
            )
            source_path, source_root = self._asset_source_path(asset)
            source_hash, _ = self.repository.sha256_file(source_path, source_root)
            if source_hash != override.source_sha256:
                raise ProjectIntegrityError(
                    ["Pinned override source no longer matches source_sha256."]
                )
            project_directory = self.repository.project_directory(
                project.project_id, project.production_type
            )
            local_path = self._override_file_path(project_directory, override)
            local_hash, _ = self.repository.sha256_file(
                local_path,
                project_directory / "local_overrides" / override.override_id,
            )
            updated_override = replace(override, override_sha256=local_hash)
            updated_project = replace(
                project,
                local_overrides=tuple(
                    updated_override if item.override_id == override_id else item
                    for item in project.local_overrides
                ),
                updated_at=self._utc_timestamp(),
            )
            self._persist(updated_project)
            return updated_override

    def validate_project(self, project_id: str) -> List[str]:
        """Check structure, pinned assets, source hashes, and override hashes."""
        issues: List[str] = []
        with self._asset_then_project_lock():
            project = self._get_project_unlocked(project_id)
            project_directory = self.repository.project_directory(
                project.project_id, project.production_type
            )
            for folder in PROJECT_FOLDERS:
                folder_path = self.repository.safe_path(
                    project_directory / folder,
                    project_directory,
                )
                if not folder_path.is_dir():
                    issues.append("Missing project folder: {}".format(folder_path))

            for pinned_asset in project.assets:
                try:
                    self._validate_asset_version(
                        pinned_asset.asset_id,
                        pinned_asset.version,
                    )
                except ProjectAssetError as error:
                    issues.append(str(error))

            for override in project.local_overrides:
                issues.extend(
                    self._validate_override(
                        project,
                        project_directory,
                        override,
                    )
                )
        return issues

    def open_project(self, project_id: str) -> Project:
        """Validate and set the in-memory active project, without starting Blender."""
        issues = self.validate_project(project_id)
        if issues:
            raise ProjectIntegrityError(issues)
        project = self.get_project(project_id)
        self.active_project_id = project.project_id
        return project

    def close_project(self) -> None:
        """Close the active in-memory project context."""
        self.active_project_id = None

    def archive_project(self, project_id: str) -> Project:
        """Mark an active project archived without moving or deleting its files."""
        with ProjectLibraryLock(self.root, self.projects_dir):
            project = self._require_active_project(project_id)
            archived = self._persist(
                replace(
                    project,
                    status="archived",
                    updated_at=self._utc_timestamp(),
                )
            )
        if self.active_project_id == project_id:
            self.close_project()
        return archived

    @contextmanager
    def _asset_then_project_lock(self) -> Iterator[None]:
        """Acquire locks in the sole permitted order: assets, then projects."""
        with AssetLibraryLock(self.root, self.asset_library):
            with ProjectLibraryLock(self.root, self.projects_dir):
                yield

    def _read_catalog(self) -> List[Project]:
        projects: List[Project] = []
        seen_ids = set()
        for production_type in PRODUCTION_TYPES:
            production_root = self.repository.production_root(production_type)
            for directory in sorted(production_root.iterdir()):
                directory = self.repository.safe_path(
                    directory,
                    production_root,
                )
                if not directory.is_dir():
                    raise ProjectStorageError(
                        "Unexpected non-directory in production root: {}".format(
                            directory
                        )
                    )
                manifest = self.repository.read_manifest(
                    directory.name,
                    production_type,
                )
                project = self.validator.validate(manifest)
                if (
                    project.project_id != directory.name
                    or project.production_type != production_type
                ):
                    raise ProjectIntegrityError(
                        [
                            "Project manifest identity does not match its directory: "
                            "{}".format(directory)
                        ]
                    )
                if project.project_id in seen_ids:
                    raise ProjectIntegrityError(
                        [
                            "project_id '{}' appears more than once.".format(
                                project.project_id
                            )
                        ]
                    )
                seen_ids.add(project.project_id)
                projects.append(project)
        return projects

    def _get_project_unlocked(self, project_id: str) -> Project:
        self._validate_project_id(project_id)
        matches = [
            item for item in self._read_catalog() if item.project_id == project_id
        ]
        if not matches:
            raise ProjectNotFoundError(
                "Project '{}' does not exist.".format(project_id)
            )
        return matches[0]

    def _require_active_project(self, project_id: str) -> Project:
        project = self._get_project_unlocked(project_id)
        if project.status == "archived":
            raise ProjectArchivedError(
                "Archived project '{}' is read-only.".format(project_id)
            )
        return project

    def _persist(self, project: Project) -> Project:
        data = project.to_dict()
        validated = self.validator.validate(data)
        existing = self._get_project_unlocked(validated.project_id)
        if existing.status == "archived":
            raise ProjectArchivedError(
                "Archived project '{}' is read-only.".format(validated.project_id)
            )
        if validated.status != existing.status and validated.status != "archived":
            raise ProjectConflictError(
                "Project status can only change through the archive operation."
            )
        self.repository.write_manifest_atomic(
            validated.project_id,
            validated.production_type,
            validated.to_dict(),
        )
        return validated

    def _validate_asset_version(self, asset_id: str, version: str) -> Asset:
        try:
            return self.asset_manager.validate_asset(asset_id, version)
        except AssetManagerError as error:
            raise ProjectAssetError(
                "Asset {} version {} is unavailable or invalid: {}".format(
                    asset_id, version, error
                )
            ) from error

    @staticmethod
    def _require_pinned_version(
        project: Project,
        asset_id: str,
        version: str,
    ) -> None:
        if not any(
            item.asset_id == asset_id and item.version == version
            for item in project.assets
        ):
            raise ProjectAssetError(
                "Override source {} version {} must be pinned in the project first."
                .format(asset_id, version)
            )

    def _asset_source_path(self, asset: Asset) -> Tuple[Path, Path]:
        version_root = (
            self.asset_library
            / asset.category
            / asset.asset_id
            / "versions"
            / asset.version
        )
        files_root = version_root / "files"
        source_path = self.repository.safe_path(
            self.root / Path(asset.file_path),
            files_root,
        )
        if not source_path.is_file():
            raise ProjectAssetError(
                "Pinned source payload is missing: {}".format(source_path)
            )
        return source_path, files_root

    def _get_override(self, project: Project, override_id: str) -> LocalOverride:
        for override in project.local_overrides:
            if override.override_id == override_id:
                return override
        raise ProjectNotFoundError(
            "Local override '{}' does not exist in project {}.".format(
                override_id, project.project_id
            )
        )

    def _override_file_path(
        self,
        project_directory: Path,
        override: LocalOverride,
    ) -> Path:
        self.validator.validate_override_record(override.to_dict())
        override_directory = project_directory / "local_overrides" / override.override_id
        return self.repository.safe_path(
            project_directory / Path(override.file_path),
            override_directory,
        )

    def _validate_override(
        self,
        project: Project,
        project_directory: Path,
        override: LocalOverride,
    ) -> List[str]:
        issues: List[str] = []
        try:
            self._require_pinned_version(
                project,
                override.source_asset_id,
                override.source_version,
            )
            asset = self._validate_asset_version(
                override.source_asset_id,
                override.source_version,
            )
            source_path, source_root = self._asset_source_path(asset)
            source_hash, _ = self.repository.sha256_file(source_path, source_root)
            if source_hash != override.source_sha256:
                issues.append(
                    "Override {} source SHA-256 does not match its pinned source."
                    .format(override.override_id)
                )
            local_path = self._override_file_path(project_directory, override)
            local_root = (
                project_directory / "local_overrides" / override.override_id
            )
            local_hash, _ = self.repository.sha256_file(local_path, local_root)
            if local_hash != override.override_sha256:
                issues.append(
                    "Override {} SHA-256 mismatch; local file changed or is damaged."
                    .format(override.override_id)
                )
        except (
            ProjectAssetError,
            ProjectStorageError,
            ProjectValidationError,
        ) as error:
            issues.append(
                "Override {} is invalid: {}".format(override.override_id, error)
            )
        return issues

    @staticmethod
    def _validate_project_id(project_id: str) -> None:
        if not isinstance(project_id, str) or _PROJECT_ID_PATTERN.fullmatch(
            project_id
        ) is None:
            raise ProjectValidationError(
                "project_id and override_id must be canonical UUID version 4 values."
            )
        try:
            parsed = uuid.UUID(project_id)
        except ValueError as error:
            raise ProjectValidationError(
                "Invalid UUID value: {}".format(project_id)
            ) from error
        if parsed.version != 4 or str(parsed) != project_id:
            raise ProjectValidationError(
                "project_id and override_id must be canonical UUID version 4 values."
            )

    @staticmethod
    def _utc_timestamp() -> str:
        return (
            datetime.now(timezone.utc)
            .isoformat(timespec="microseconds")
            .replace("+00:00", "Z")
        )
