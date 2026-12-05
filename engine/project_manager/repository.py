"""Safe project storage, atomic manifests, and verified local file copies."""

import hashlib
import json
import os
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from engine.core.error_handler import PathValidationError
from engine.core.path_manager import resolve_project_path
from engine.project_manager.models import (
    PROJECT_FOLDERS,
    PRODUCTION_TYPES,
)

PathInput = Union[str, Path]
_COPY_CHUNK_SIZE = 1024 * 1024


class ProjectStorageError(RuntimeError):
    """Raised when a project file operation cannot be completed safely."""


@dataclass
class StagedProject:
    """Identity snapshot for a staging directory created by this operation."""

    path: Path
    directory_info: os.stat_result
    created_directories: List[Tuple[Path, os.stat_result]] = field(default_factory=list)
    manifest_info: Optional[os.stat_result] = None


@dataclass
class StagedOverride:
    """Identity snapshot used to clean only files created by one override call."""

    directory: Path
    directory_info: os.stat_result
    file_path: Path
    file_info: Optional[os.stat_result] = None


class ProjectRepository:
    """Persist project records and enforce the project's filesystem boundary."""

    def __init__(self, root: PathInput, projects_dir: PathInput) -> None:
        self.root = Path(root).resolve()
        try:
            self.projects_dir = resolve_project_path(
                self.root, projects_dir, allowed_root=self.root
            )
        except PathValidationError as error:
            raise ProjectStorageError(
                "Projects directory is unsafe: {}".format(error)
            ) from error

        for production_type in PRODUCTION_TYPES:
            production_root = self.production_root(production_type)
            if not production_root.is_dir():
                raise ProjectStorageError(
                    "Required production root does not exist: {}".format(
                        production_root
                    )
                )

    def production_root(self, production_type: str) -> Path:
        if production_type not in PRODUCTION_TYPES:
            raise ProjectStorageError(
                "Unsupported production type: {}".format(production_type)
            )
        return self.safe_path(
            self.projects_dir / production_type,
            self.projects_dir,
        )

    def project_directory(self, project_id: str, production_type: str) -> Path:
        return self.safe_path(
            self.production_root(production_type) / project_id,
            self.production_root(production_type),
        )

    def project_manifest(self, project_id: str, production_type: str) -> Path:
        return self.safe_path(
            self.project_directory(project_id, production_type) / "project.json",
            self.production_root(production_type),
        )

    def safe_path(self, path: PathInput, allowed_root: PathInput) -> Path:
        try:
            return resolve_project_path(
                self.root,
                path,
                allowed_root=allowed_root,
            )
        except PathValidationError as error:
            raise ProjectStorageError(str(error)) from error

    def prepare_project(self, data: Dict[str, Any]) -> StagedProject:
        """Create a complete project under staging, tracking owned entries."""
        staging_root = self.safe_path(
            self.projects_dir / ".staging",
            self.projects_dir,
        )
        try:
            staging_root.mkdir(exist_ok=True)
            self.safe_path(staging_root, self.projects_dir)
            staging_path = Path(
                tempfile.mkdtemp(prefix="project-stage-", dir=str(staging_root))
            )
            staging_path = self.safe_path(staging_path, staging_root)
            staged = StagedProject(
                path=staging_path,
                directory_info=staging_path.lstat(),
            )
            for folder_name in PROJECT_FOLDERS:
                folder = self.safe_path(staged.path / folder_name, staged.path)
                folder.mkdir()
                staged.created_directories.append((folder, folder.lstat()))
            self._write_initial_manifest(staged, data)
            return staged
        except (OSError, ValueError, TypeError, ProjectStorageError) as error:
            if "staged" in locals():
                self.cleanup_staged_project(staged)
            raise ProjectStorageError(
                "Could not prepare project staging directory: {}".format(error)
            ) from error

    def publish_project(
        self,
        staged: StagedProject,
        project_id: str,
        production_type: str,
    ) -> Path:
        """Publish a complete new project without replacing an existing folder."""
        target = self.project_directory(project_id, production_type)
        staged_path = self.safe_path(staged.path, self.projects_dir)
        if target.exists():
            raise ProjectStorageError(
                "Project destination already exists and will not be replaced: "
                "{}".format(target)
            )
        self._verify_owned_entry(staged_path, staged.directory_info, directory=True)
        self.safe_path(target.parent, self.projects_dir)
        self.safe_path(target, target.parent)
        try:
            os.rename(str(staged_path), str(target))
        except OSError as error:
            raise ProjectStorageError(
                "Could not publish project {}: {}".format(project_id, error)
            ) from error
        return target

    def cleanup_staged_project(self, staged: StagedProject) -> None:
        """Remove only empty directories and the manifest owned by this attempt."""
        staging_path = self.safe_path(staged.path, self.projects_dir)
        if not staging_path.exists():
            return
        self._verify_owned_entry(staging_path, staged.directory_info, directory=True)
        manifest_path = self.safe_path(
            staging_path / "project.json",
            staging_path,
        )
        if staged.manifest_info is not None and manifest_path.exists():
            self._verify_owned_entry(
                manifest_path, staged.manifest_info, directory=False
            )
            manifest_path.unlink()
        for directory, identity in reversed(staged.created_directories):
            directory = self.safe_path(directory, staging_path)
            if directory.exists():
                self._verify_owned_entry(directory, identity, directory=True)
                try:
                    directory.rmdir()
                except OSError as error:
                    raise ProjectStorageError(
                        "Staging directory contains entries not owned by this "
                        "operation; left untouched: {}".format(directory)
                    ) from error
        try:
            staging_path.rmdir()
        except OSError as error:
            raise ProjectStorageError(
                "Staging directory contains entries not owned by this operation; "
                "left untouched: {}".format(staging_path)
            ) from error

    def create_override_staging(
        self,
        project_directory: Path,
        filename: str,
    ) -> StagedOverride:
        """Create a unique, empty override staging folder."""
        overrides_root = self.safe_path(
            project_directory / "local_overrides",
            project_directory,
        )
        staging_directory = Path(
            tempfile.mkdtemp(prefix=".override-stage-", dir=str(overrides_root))
        )
        staging_directory = self.safe_path(staging_directory, overrides_root)
        directory_info = staging_directory.lstat()
        target_file = self.safe_path(
            staging_directory / filename,
            staging_directory,
        )
        try:
            with target_file.open("xb") as target:
                file_info = os.fstat(target.fileno())
                self._verify_open_file(
                    target_file, target.fileno(), staging_directory
                )
            return StagedOverride(
                directory=staging_directory,
                directory_info=directory_info,
                file_path=target_file,
                file_info=file_info,
            )
        except (OSError, ProjectStorageError) as error:
            self._cleanup_owned_override_directory(
                staging_directory,
                directory_info,
                target_file,
                locals().get("file_info"),
            )
            raise ProjectStorageError(
                "Could not prepare local override staging: {}".format(error)
            ) from error

    def publish_override(
        self,
        staged: StagedOverride,
        project_directory: Path,
        override_id: str,
        filename: str,
    ) -> Path:
        """Move the staged payload into a new, non-overwriting override folder."""
        overrides_root = self.safe_path(
            project_directory / "local_overrides",
            project_directory,
        )
        target_directory = self.safe_path(
            overrides_root / override_id,
            overrides_root,
        )
        target_file = self.safe_path(
            target_directory / filename,
            target_directory,
        )
        staged_directory = self.safe_path(staged.directory, overrides_root)
        if target_directory.exists() or target_file.exists():
            raise ProjectStorageError(
                "Override destination already exists and will not be replaced: "
                "{}".format(target_directory)
            )
        self._verify_owned_entry(
            staged_directory, staged.directory_info, directory=True
        )
        if staged.file_info is None:
            raise ProjectStorageError(
                "Local override staging has no verified copied file."
            )
        staged_file = self.safe_path(staged.file_path, staged_directory)
        self._verify_owned_entry(staged_file, staged.file_info, directory=False)
        try:
            os.rename(str(staged_directory), str(target_directory))
        except OSError as error:
            raise ProjectStorageError(
                "Could not publish local override {}: {}".format(override_id, error)
            ) from error
        return target_directory

    def cleanup_staged_override(self, staged: StagedOverride) -> None:
        directory = self.safe_path(staged.directory, staged.directory.parent)
        if directory.exists():
            self._cleanup_owned_override_directory(
                directory,
                staged.directory_info,
                self.safe_path(staged.file_path, directory),
                staged.file_info,
            )

    def cleanup_published_override(
        self,
        project_directory: Path,
        override_id: str,
        filename: str,
        directory_info: os.stat_result,
        file_info: os.stat_result,
    ) -> None:
        directory = self.safe_path(
            project_directory / "local_overrides" / override_id,
            project_directory / "local_overrides",
        )
        file_path = self.safe_path(directory / filename, directory)
        if directory.exists():
            self._cleanup_owned_override_directory(
                directory,
                directory_info,
                file_path,
                file_info,
            )

    def _cleanup_owned_override_directory(
        self,
        directory: Path,
        directory_info: os.stat_result,
        file_path: Path,
        file_info: Optional[os.stat_result],
    ) -> None:
        directory = self.safe_path(directory, directory.parent)
        if not directory.exists():
            return
        self._verify_owned_entry(directory, directory_info, directory=True)
        file_path = self.safe_path(file_path, directory)
        if file_info is not None and file_path.exists():
            self._verify_owned_entry(file_path, file_info, directory=False)
            file_path.unlink()
        try:
            directory.rmdir()
        except OSError as error:
            raise ProjectStorageError(
                "Override staging contains entries not owned by this operation; "
                "left untouched: {}".format(directory)
            ) from error

    def read_manifest(self, project_id: str, production_type: str) -> Dict[str, Any]:
        path = self.project_manifest(project_id, production_type)
        project_directory = self.project_directory(project_id, production_type)
        if not path.is_file():
            raise ProjectStorageError(
                "Project manifest does not exist: {}".format(path)
            )
        try:
            with path.open("r", encoding="utf-8") as manifest_file:
                self._verify_open_file(
                    path, manifest_file.fileno(), project_directory
                )
                data = json.load(
                    manifest_file,
                    parse_constant=self._reject_non_finite_constant,
                    object_pairs_hook=self._reject_duplicate_object_pairs,
                )
                self._verify_open_file(
                    path, manifest_file.fileno(), project_directory
                )
        except FileNotFoundError as error:
            raise ProjectStorageError(
                "Project manifest does not exist: {}".format(path)
            ) from error
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            raise ProjectStorageError(
                "Could not read project manifest {}: {}".format(path, error)
            ) from error
        if not isinstance(data, dict):
            raise ProjectStorageError(
                "Project manifest must contain a JSON object: {}".format(path)
            )
        return data

    def write_manifest_atomic(
        self,
        project_id: str,
        production_type: str,
        data: Dict[str, Any],
    ) -> None:
        """Replace one manifest atomically, retaining its previous bytes on failure."""
        project_directory = self.project_directory(project_id, production_type)
        manifest_path = self.safe_path(
            project_directory / "project.json",
            project_directory,
        )
        if not manifest_path.is_file():
            raise ProjectStorageError(
                "Cannot update a missing project manifest: {}".format(manifest_path)
            )

        temporary_path: Optional[Path] = None
        temporary_info: Optional[os.stat_result] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                prefix=".project-json-",
                suffix=".tmp",
                dir=str(project_directory),
                delete=False,
            ) as temporary_file:
                temporary_path = Path(temporary_file.name)
                temporary_info = os.fstat(temporary_file.fileno())
                json.dump(
                    data,
                    temporary_file,
                    ensure_ascii=False,
                    indent=2,
                    allow_nan=False,
                )
                temporary_file.write("\n")
                temporary_file.flush()
                os.fsync(temporary_file.fileno())

            self.safe_path(temporary_path, project_directory)
            self._verify_owned_entry(
                temporary_path, temporary_info, directory=False
            )
            self.safe_path(manifest_path, project_directory)
            os.replace(str(temporary_path), str(manifest_path))
            temporary_path = None
        except (OSError, TypeError, ValueError, ProjectStorageError) as error:
            raise ProjectStorageError(
                "Could not atomically update project manifest {}: {}".format(
                    manifest_path, error
                )
            ) from error
        finally:
            if (
                temporary_path is not None
                and temporary_info is not None
            ):
                temporary_path = self.safe_path(
                    temporary_path,
                    project_directory,
                )
                if temporary_path.exists():
                    self._verify_owned_entry(
                        temporary_path, temporary_info, directory=False
                    )
                    temporary_path.unlink()

    def copy_and_verify_source(
        self,
        source_path: Path,
        source_version_directory: Path,
        destination_path: Path,
        destination_directory: Path,
        expected_destination_info: os.stat_result,
    ) -> Tuple[str, str, os.stat_result, os.stat_result]:
        """Copy, hash, and reread the source before accepting an override."""
        source = self.safe_path(source_path, source_version_directory)
        destination = self.safe_path(destination_path, destination_directory)
        source_digest = hashlib.sha256()
        source_info: Optional[os.stat_result] = None
        try:
            with source.open("rb") as source_file:
                self._verify_open_file(
                    source, source_file.fileno(), source_version_directory
                )
                source_info = os.fstat(source_file.fileno())
                with destination.open("r+b") as target_file:
                    self._verify_open_file(
                        destination, target_file.fileno(), destination_directory
                    )
                    destination_before = os.fstat(target_file.fileno())
                    if not os.path.samestat(
                        destination_before, expected_destination_info
                    ):
                        raise ProjectStorageError(
                            "Override staging file was replaced before copying."
                        )
                    target_file.seek(0)
                    target_file.truncate(0)
                    while True:
                        chunk = source_file.read(_COPY_CHUNK_SIZE)
                        if not chunk:
                            break
                        source_digest.update(chunk)
                        target_file.write(chunk)
                    target_file.flush()
                    os.fsync(target_file.fileno())
                    destination_info = os.fstat(target_file.fileno())
                self._verify_open_file(
                    source, source_file.fileno(), source_version_directory
                )
                source_after_copy = os.fstat(source_file.fileno())

            copied_source_hash = source_digest.hexdigest()
            copied_file_hash, checked_destination_info = self.sha256_file(
                destination, destination_directory
            )
            reread_source_hash, reread_source_info = self.sha256_file(
                source, source_version_directory
            )
            if (
                source_info is None
                or not self._same_snapshot(source_info, source_after_copy)
                or not self._same_snapshot(source_info, reread_source_info)
                or copied_source_hash != reread_source_hash
                or copied_source_hash != copied_file_hash
                or not os.path.samestat(destination_info, checked_destination_info)
            ):
                raise ProjectStorageError(
                    "Source or copied override changed during verification."
                )
            return (
                copied_source_hash,
                copied_file_hash,
                source_info,
                destination_info,
            )
        except (OSError, PathValidationError) as error:
            raise ProjectStorageError(
                "Could not safely copy and verify source {}: {}".format(
                    source_path, error
                )
            ) from error

    def sha256_file(
        self, path: Path, allowed_root: Path
    ) -> Tuple[str, os.stat_result]:
        safe_file = self.safe_path(path, allowed_root)
        digest = hashlib.sha256()
        try:
            with safe_file.open("rb") as file_handle:
                self._verify_open_file(
                    safe_file, file_handle.fileno(), allowed_root
                )
                before = os.fstat(file_handle.fileno())
                while True:
                    chunk = file_handle.read(_COPY_CHUNK_SIZE)
                    if not chunk:
                        break
                    digest.update(chunk)
                self._verify_open_file(
                    safe_file, file_handle.fileno(), allowed_root
                )
                after = os.fstat(file_handle.fileno())
            if not self._same_snapshot(before, after):
                raise ProjectStorageError(
                    "File changed while computing SHA-256: {}".format(safe_file)
                )
            return digest.hexdigest(), after
        except (OSError, PathValidationError) as error:
            raise ProjectStorageError(
                "Could not hash file {}: {}".format(safe_file, error)
            ) from error

    def _write_initial_manifest(
        self, staged: StagedProject, data: Dict[str, Any]
    ) -> None:
        manifest_path = self.safe_path(
            staged.path / "project.json",
            staged.path,
        )
        with manifest_path.open("x", encoding="utf-8") as manifest_file:
            staged.manifest_info = os.fstat(manifest_file.fileno())
            json.dump(
                data,
                manifest_file,
                ensure_ascii=False,
                indent=2,
                allow_nan=False,
            )
            manifest_file.write("\n")
            manifest_file.flush()
            os.fsync(manifest_file.fileno())

    def _verify_open_file(
        self,
        path: Path,
        descriptor: int,
        allowed_root: Path,
    ) -> None:
        safe_path = self.safe_path(path, allowed_root)
        try:
            path_info = safe_path.lstat()
            descriptor_info = os.fstat(descriptor)
        except OSError as error:
            raise ProjectStorageError(
                "Could not verify opened file {}: {}".format(path, error)
            ) from error
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if (
            not stat.S_ISREG(descriptor_info.st_mode)
            or stat.S_ISLNK(path_info.st_mode)
            or getattr(path_info, "st_file_attributes", 0) & reparse_flag
            or descriptor_info.st_nlink != 1
            or not os.path.samestat(path_info, descriptor_info)
        ):
            raise ProjectStorageError(
                "Opened file changed or is a reparse point: {}".format(path)
            )

    @staticmethod
    def _verify_owned_entry(
        path: Path,
        expected_info: os.stat_result,
        directory: bool,
    ) -> None:
        try:
            actual_info = path.lstat()
        except OSError as error:
            raise ProjectStorageError(
                "Could not verify operation-owned path {}: {}".format(path, error)
            ) from error
        is_expected_type = (
            stat.S_ISDIR(actual_info.st_mode)
            if directory
            else stat.S_ISREG(actual_info.st_mode)
        )
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if (
            not is_expected_type
            or stat.S_ISLNK(actual_info.st_mode)
            or getattr(actual_info, "st_file_attributes", 0) & reparse_flag
            or not os.path.samestat(actual_info, expected_info)
        ):
            raise ProjectStorageError(
                "Refusing to replace or remove a path not owned by this operation: "
                "{}".format(path)
            )

    @staticmethod
    def _same_snapshot(first: os.stat_result, second: os.stat_result) -> bool:
        return (
            os.path.samestat(first, second)
            and first.st_size == second.st_size
            and first.st_mtime_ns == second.st_mtime_ns
            and first.st_ctime_ns == second.st_ctime_ns
        )

    @staticmethod
    def _reject_non_finite_constant(value: str) -> None:
        raise ValueError("Non-standard JSON numeric constant: {}".format(value))

    @staticmethod
    def _reject_duplicate_object_pairs(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
        document: Dict[str, Any] = {}
        for key, value in pairs:
            if key in document:
                raise ValueError(
                    "Duplicate JSON object key is not allowed: {}".format(key)
                )
            document[key] = value
        return document
