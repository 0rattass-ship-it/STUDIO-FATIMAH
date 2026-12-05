"""Safe scene storage, immutable snapshots, and atomic project-local manifests."""

import json
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from engine.core.error_handler import PathValidationError
from engine.project_manager.repository import ProjectRepository, ProjectStorageError
from engine.scene_manager.validator import SceneValidationError, SceneValidator

PathInput = Union[str, Path]


class SceneStorageError(RuntimeError):
    """Raised when scene data cannot be read or persisted safely."""


@dataclass
class StagedScene:
    """Filesystem identities created while preparing one scene directory."""

    path: Path
    directory_info: os.stat_result
    versions_directory: Path
    versions_directory_info: os.stat_result
    manifest_path: Path
    manifest_info: os.stat_result
    initial_version_path: Path
    initial_version_info: os.stat_result
    published_path: Optional[Path] = None


class SceneRepository:
    """Persist scenes beneath a Project Manager-owned project boundary."""

    def __init__(
        self,
        project_repository: ProjectRepository,
        validator: SceneValidator,
    ) -> None:
        self.project_repository = project_repository
        self.root = project_repository.root
        self.validator = validator

    def scenes_directory(self, project_directory: Path) -> Path:
        return self.safe_path(project_directory / "scenes", project_directory)

    def scene_directory(self, project_directory: Path, scene_id: str) -> Path:
        return self.safe_path(
            self.scenes_directory(project_directory) / scene_id,
            self.scenes_directory(project_directory),
        )

    def scene_manifest(self, project_directory: Path, scene_id: str) -> Path:
        scene_directory = self.scene_directory(project_directory, scene_id)
        return self.safe_path(scene_directory / "scene.json", scene_directory)

    def scene_index_path(self, project_directory: Path) -> Path:
        scenes_directory = self.scenes_directory(project_directory)
        return self.safe_path(
            scenes_directory / "scene_index.json",
            scenes_directory,
        )

    def transaction_directory(self, project_directory: Path) -> Path:
        scenes_directory = self.scenes_directory(project_directory)
        path = self.safe_path(scenes_directory / ".transactions", scenes_directory)
        if path.exists() and not path.is_dir():
            raise SceneStorageError(
                "Scene transaction path is not a directory: {}".format(path)
            )
        return path

    def transaction_path(
        self,
        project_directory: Path,
        transaction_id: str,
    ) -> Path:
        directory = self.transaction_directory(project_directory)
        return self.safe_path(
            directory / "{}.json".format(transaction_id),
            directory,
        )

    def publish_transaction_record(
        self,
        project_directory: Path,
        transaction_id: str,
        data: bytes,
    ) -> Path:
        directory = self.transaction_directory(project_directory)
        directory.mkdir(exist_ok=True)
        self.safe_path(directory, self.scenes_directory(project_directory))
        target = self.transaction_path(project_directory, transaction_id)
        self.write_new_bytes(target, directory, data)
        return target

    def ensure_scene_layout(
        self,
        project_directory: Path,
        scene_id: str,
    ) -> Tuple[Path, Path]:
        scene_directory = self.scene_directory(project_directory, scene_id)
        scenes_directory = self.scenes_directory(project_directory)
        if scene_directory.exists():
            self.safe_path(scene_directory, scenes_directory)
            if not scene_directory.is_dir():
                raise SceneStorageError(
                    "Scene path is not a directory: {}".format(scene_directory)
                )
        else:
            scene_directory.mkdir()
        versions_directory = self.safe_path(
            scene_directory / "versions",
            scene_directory,
        )
        if versions_directory.exists():
            if not versions_directory.is_dir():
                raise SceneStorageError(
                    "Scene versions path is not a directory: {}".format(
                        versions_directory
                    )
                )
        else:
            versions_directory.mkdir()
        self.safe_path(versions_directory, scene_directory)
        return scene_directory, versions_directory

    def transaction_scene_staging_path(
        self,
        project_directory: Path,
        transaction_id: str,
    ) -> Path:
        scenes_directory = self.scenes_directory(project_directory)
        staging_root = self.safe_path(scenes_directory / ".staging", scenes_directory)
        return self.safe_path(
            staging_root / ".scene-tx-{}".format(transaction_id),
            staging_root,
        )

    def prepare_transaction_scene(
        self,
        project_directory: Path,
        transaction_id: str,
        scene_id: str,
        version: str,
        scene_bytes: bytes,
    ) -> Path:
        """Stage a complete initial scene directory before journal publication."""
        from engine.scene_manager.transactions import strict_json_loads

        staging_root = self.safe_path(
            self.scenes_directory(project_directory) / ".staging",
            self.scenes_directory(project_directory),
        )
        staging_root.mkdir(exist_ok=True)
        self.safe_path(staging_root, self.scenes_directory(project_directory))
        stage = self.transaction_scene_staging_path(project_directory, transaction_id)
        stage.mkdir()
        self.safe_path(stage, staging_root)
        scene_directory = self.safe_path(stage / "scene", stage)
        scene_directory.mkdir()
        versions_directory = self.safe_path(
            scene_directory / "versions",
            scene_directory,
        )
        versions_directory.mkdir()
        parsed = strict_json_loads(scene_bytes, "staged initial scene")
        try:
            self.validator.validate_scene(parsed, parsed["project_id"])
        except (KeyError, SceneValidationError) as error:
            raise SceneStorageError(
                "Initial scene staging data is invalid: {}".format(error)
            ) from error
        if parsed["scene_id"] != scene_id or parsed["version"] != version:
            raise SceneStorageError(
                "Initial scene staging identity does not match its path."
            )
        self.write_new_bytes(
            self.safe_path(scene_directory / "scene.json", scene_directory),
            scene_directory,
            scene_bytes,
        )
        self.write_new_bytes(
            self.safe_path(versions_directory / "{}.json".format(version), versions_directory),
            versions_directory,
            scene_bytes,
        )
        return stage

    def publish_transaction_scene(
        self,
        project_directory: Path,
        transaction_id: str,
        scene_id: str,
        version: str,
        scene_bytes: bytes,
    ) -> Path:
        """Publish a verified, complete initial scene directory without replacement."""
        stage = self.transaction_scene_staging_path(project_directory, transaction_id)
        target = self.scene_directory(project_directory, scene_id)
        scenes_directory = self.scenes_directory(project_directory)
        if target.exists():
            raise SceneStorageError(
                "Scene destination already exists and will not be replaced: "
                "{}".format(scene_id)
            )
        if not stage.is_dir():
            raise SceneStorageError(
                "Committed scene transaction staging directory is missing."
            )
        staged_scene = self.safe_path(stage / "scene", stage)
        staged_versions = self.safe_path(
            staged_scene / "versions",
            staged_scene,
        )
        stage_entries = {path.name for path in stage.iterdir()}
        scene_entries = {path.name for path in staged_scene.iterdir()}
        version_entries = {path.name for path in staged_versions.iterdir()}
        if (
            stage_entries != {"scene"}
            or scene_entries != {"scene.json", "versions"}
            or version_entries != {"{}.json".format(version)}
        ):
            raise SceneStorageError(
                "Staged scene directory contains unexpected entries; left untouched."
            )
        staged_manifest = self.read_file_bytes(
            staged_scene / "scene.json",
            staged_scene,
        )
        staged_snapshot = self.read_file_bytes(
            staged_versions / "{}.json".format(version),
            staged_versions,
        )
        if staged_manifest != scene_bytes or staged_snapshot != scene_bytes:
            raise SceneStorageError(
                "Staged scene files do not match the committed transaction."
            )
        self.safe_path(target, scenes_directory)
        os.rename(str(staged_scene), str(target))
        stage.rmdir()
        self.verify_transaction_scene_directory(
            project_directory,
            scene_id,
            version,
            scene_bytes,
        )
        return target

    def verify_transaction_scene_directory(
        self,
        project_directory: Path,
        scene_id: str,
        version: str,
        scene_bytes: bytes,
    ) -> None:
        scene_directory = self.scene_directory(project_directory, scene_id)
        versions_directory = self.safe_path(
            scene_directory / "versions",
            scene_directory,
        )
        entries = {path.name for path in scene_directory.iterdir()}
        version_entries = {path.name for path in versions_directory.iterdir()}
        if (
            entries != {"scene.json", "versions"}
            or version_entries != {"{}.json".format(version)}
        ):
            raise SceneStorageError(
                "Published initial scene directory contains unexpected entries."
            )
        manifest = self.read_file_bytes(
            scene_directory / "scene.json",
            scene_directory,
        )
        snapshot = self.read_file_bytes(
            versions_directory / "{}.json".format(version),
            versions_directory,
        )
        if manifest != scene_bytes or snapshot != scene_bytes:
            raise SceneStorageError(
                "Published initial scene files do not match the transaction."
            )

    def cleanup_empty_transaction_stage(
        self,
        project_directory: Path,
        transaction_id: str,
    ) -> None:
        stage = self.transaction_scene_staging_path(project_directory, transaction_id)
        if not stage.exists():
            return
        if not stage.is_dir():
            raise SceneStorageError(
                "Scene transaction staging entry is not a directory: {}".format(stage)
            )
        if any(stage.iterdir()):
            raise SceneStorageError(
                "Scene transaction staging contains unowned entries; left untouched."
            )
        stage.rmdir()

    def cleanup_transaction_temp_links(
        self,
        project_directory: Path,
        journal_path: Path,
        journal_bytes: bytes,
    ) -> None:
        """Remove only temp hard-links proven to be the committed journal file."""
        transaction_directory = self.transaction_directory(project_directory)
        journal = self.safe_path(journal_path, transaction_directory)
        journal_info = journal.lstat()
        for candidate in transaction_directory.glob(".scene-tx-*.tmp"):
            candidate = self.safe_path(candidate, transaction_directory)
            try:
                candidate_info = candidate.lstat()
            except FileNotFoundError:
                continue
            self._verify_owned_file(
                candidate,
                candidate_info,
                transaction_directory,
            )
            if not os.path.samestat(candidate_info, journal_info):
                continue
            if candidate_info.st_size != len(journal_bytes):
                raise SceneStorageError(
                    "Journal temp link size differs from the committed record."
                )
            self._verify_owned_file(
                candidate,
                candidate_info,
                transaction_directory,
            )
            candidate.unlink()

    def read_file_bytes(
        self,
        path: Path,
        allowed_root: Path,
        allow_hardlinks: bool = False,
    ) -> bytes:
        data = self.read_file_bytes_optional(
            path,
            allowed_root,
            allow_hardlinks=allow_hardlinks,
        )
        if data is None:
            raise SceneStorageError(
                "Scene data file does not exist: {}".format(path)
            )
        return data

    def read_file_bytes_optional(
        self,
        path: Path,
        allowed_root: Path,
        allow_hardlinks: bool = False,
    ) -> Optional[bytes]:
        safe_file = self.safe_path(path, allowed_root)
        try:
            with safe_file.open("rb") as file_handle:
                self._verify_open_file(
                    safe_file,
                    file_handle.fileno(),
                    allowed_root,
                    allow_hardlinks=allow_hardlinks,
                )
                data = file_handle.read()
                self._verify_open_file(
                    safe_file,
                    file_handle.fileno(),
                    allowed_root,
                    allow_hardlinks=allow_hardlinks,
                )
                return data
        except FileNotFoundError:
            return None
        except OSError as error:
            raise SceneStorageError(
                "Could not read scene file {}: {}".format(safe_file, error)
            ) from error

    def write_new_bytes(
        self,
        path: Path,
        allowed_root: Path,
        data: bytes,
    ) -> os.stat_result:
        """Publish bytes without replacing an existing entry."""
        target = self.safe_path(path, allowed_root)
        temporary_path: Optional[Path] = None
        temporary_info: Optional[os.stat_result] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                prefix=".scene-tx-",
                suffix=".tmp",
                dir=str(target.parent),
                delete=False,
            ) as temporary_file:
                temporary_path = Path(temporary_file.name)
                temporary_info = os.fstat(temporary_file.fileno())
                temporary_file.write(data)
                temporary_file.flush()
                os.fsync(temporary_file.fileno())
            self._verify_owned_file(
                temporary_path,
                temporary_info,
                allowed_root,
            )
            self.safe_path(target, allowed_root)
            try:
                os.link(str(temporary_path), str(target))
            except FileExistsError as error:
                raise SceneStorageError(
                    "Scene destination already exists and will not be replaced: "
                    "{}".format(target)
                ) from error
            target_info = target.lstat()
            self._verify_owned_file(target, target_info, allowed_root)
            if target.read_bytes() != data:
                raise SceneStorageError(
                    "Published scene file differs from its staged bytes: {}".format(
                        target
                    )
                )
            temporary_path.unlink()
            temporary_path = None
            return target_info
        except (OSError, ValueError, SceneStorageError) as error:
            raise SceneStorageError(
                "Could not publish new scene file {}: {}".format(target, error)
            ) from error
        finally:
            if temporary_path is not None and temporary_info is not None:
                if temporary_path.exists():
                    self._verify_owned_file(
                        temporary_path,
                        temporary_info,
                        allowed_root,
                    )
                    temporary_path.unlink()

    def replace_bytes_if_hash(
        self,
        path: Path,
        allowed_root: Path,
        data: bytes,
        expected_current_hash: str,
    ) -> None:
        """Atomically replace a file only while its exact prior bytes still match."""
        from engine.scene_manager.transactions import _sha256

        target = self.safe_path(path, allowed_root)
        current = self.read_file_bytes(target, allowed_root)
        if _sha256(current) != expected_current_hash:
            raise SceneStorageError(
                "Scene file changed before replacement; refusing to overwrite: "
                "{}".format(target)
            )
        temporary_path: Optional[Path] = None
        temporary_info: Optional[os.stat_result] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                prefix=".scene-json-",
                suffix=".tmp",
                dir=str(target.parent),
                delete=False,
            ) as temporary_file:
                temporary_path = Path(temporary_file.name)
                temporary_info = os.fstat(temporary_file.fileno())
                temporary_file.write(data)
                temporary_file.flush()
                os.fsync(temporary_file.fileno())
            self._verify_owned_file(
                temporary_path,
                temporary_info,
                allowed_root,
            )
            if _sha256(self.read_file_bytes(target, allowed_root)) != expected_current_hash:
                raise SceneStorageError(
                    "Scene file changed during replacement; refusing to overwrite: "
                    "{}".format(target)
                )
            self.safe_path(target, allowed_root)
            os.replace(str(temporary_path), str(target))
            temporary_path = None
        except (OSError, ValueError, SceneStorageError) as error:
            raise SceneStorageError(
                "Could not atomically replace scene file {}: {}".format(target, error)
            ) from error
        finally:
            if temporary_path is not None and temporary_info is not None:
                if temporary_path.exists():
                    self._verify_owned_file(
                        temporary_path,
                        temporary_info,
                        allowed_root,
                    )
                    temporary_path.unlink()

    def safe_path(self, path: PathInput, allowed_root: PathInput) -> Path:
        try:
            return self.project_repository.safe_path(path, allowed_root)
        except (PathValidationError, ProjectStorageError, SceneStorageError) as error:
            raise SceneStorageError(
                "Scene path is unsafe: {}".format(error)
            ) from error

    def read_scene(self, project_directory: Path, scene_id: str) -> Dict[str, Any]:
        path = self.scene_manifest(project_directory, scene_id)
        return self._read_json(path, self.scene_directory(project_directory, scene_id))

    def read_scene_version(
        self,
        project_directory: Path,
        scene_id: str,
        version: str,
    ) -> Dict[str, Any]:
        scene_directory = self.scene_directory(project_directory, scene_id)
        versions_directory = self.safe_path(
            scene_directory / "versions",
            scene_directory,
        )
        path = self.safe_path(
            versions_directory / "{}.json".format(version),
            versions_directory,
        )
        return self._read_json(path, versions_directory)

    def read_index(
        self,
        project_directory: Path,
        project_id: str,
    ) -> Dict[str, Any]:
        index_path = self.scene_index_path(project_directory)
        if not index_path.exists():
            if self._scene_directories(project_directory):
                raise SceneStorageError(
                    "Scene index is missing while scene directories exist; "
                    "run rebuild_index() after reviewing integrity issues."
                )
            return {
                "schema_version": 2,
                "project_id": project_id,
                "updated_at": "1970-01-01T00:00:00Z",
                "scenes": [],
            }
        data = self._read_json(index_path, self.scenes_directory(project_directory))
        try:
            return self.validator.validate_index(data, project_id)
        except SceneValidationError as error:
            raise SceneStorageError(
                "Scene index is invalid: {}".format(error)
            ) from error

    def write_index_atomic(
        self,
        project_directory: Path,
        data: Dict[str, Any],
    ) -> None:
        index_path = self.scene_index_path(project_directory)
        self._write_json_atomic(
            index_path,
            self.scenes_directory(project_directory),
            data,
            require_existing=index_path.exists(),
        )

    def write_scene_atomic(
        self,
        project_directory: Path,
        scene_id: str,
        data: Dict[str, Any],
    ) -> None:
        scene_directory = self.scene_directory(project_directory, scene_id)
        self._write_json_atomic(
            self.scene_manifest(project_directory, scene_id),
            scene_directory,
            data,
            require_existing=True,
        )

    def write_version_snapshot(
        self,
        project_directory: Path,
        scene_id: str,
        version: str,
        data: Dict[str, Any],
    ) -> Tuple[Path, os.stat_result]:
        """Publish a complete immutable version file without replacing a prior one."""
        scene_directory = self.scene_directory(project_directory, scene_id)
        versions_directory = self.safe_path(
            scene_directory / "versions",
            scene_directory,
        )
        target = self.safe_path(
            versions_directory / "{}.json".format(version),
            versions_directory,
        )
        if target.exists():
            raise SceneStorageError(
                "Scene version already exists and will not be replaced: {}".format(
                    version
                )
            )

        temporary_path: Optional[Path] = None
        temporary_info: Optional[os.stat_result] = None
        target_info: Optional[os.stat_result] = None
        target_created = False
        try:
            if target.exists():
                raise SceneStorageError(
                    "Scene version already exists and will not be replaced: "
                    "{}".format(version)
                )
            from engine.scene_manager.transactions import canonical_json_bytes

            payload = canonical_json_bytes(data)
            with tempfile.NamedTemporaryFile(
                mode="wb",
                prefix=".scene-version-",
                suffix=".tmp",
                dir=str(versions_directory),
                delete=False,
            ) as temporary_file:
                temporary_path = Path(temporary_file.name)
                temporary_info = os.fstat(temporary_file.fileno())
                temporary_file.write(payload)
                temporary_file.flush()
                os.fsync(temporary_file.fileno())

            self.safe_path(temporary_path, versions_directory)
            self._verify_owned_file(
                temporary_path, temporary_info, versions_directory
            )
            self.safe_path(target, versions_directory)
            try:
                os.link(str(temporary_path), str(target))
                target_created = True
            except FileExistsError as error:
                raise SceneStorageError(
                    "Scene version already exists and will not be replaced: "
                    "{}".format(version)
                ) from error
            except OSError as error:
                raise SceneStorageError(
                    "Could not publish immutable scene version {}: {}".format(
                        version, error
                    )
                ) from error

            target_info = target.lstat()
            self._verify_owned_file(target, target_info, versions_directory)
            self._verify_owned_file(
                temporary_path, temporary_info, versions_directory
            )
            temporary_path.unlink()
            temporary_path = None
            return target, target_info
        except (OSError, TypeError, ValueError, SceneStorageError) as error:
            if target_created and target.exists() and temporary_info is not None:
                self._verify_owned_file(
                    target,
                    target_info if target_info is not None else temporary_info,
                    versions_directory,
                )
                target.unlink()
            raise SceneStorageError(
                "Could not write scene version {}: {}".format(version, error)
            ) from error
        finally:
            if temporary_path is not None and temporary_info is not None:
                if temporary_path.exists():
                    self._verify_owned_file(
                        temporary_path, temporary_info, versions_directory
                    )
                    temporary_path.unlink()

    def discard_version_snapshot(
        self,
        path: Path,
        identity: os.stat_result,
        project_directory: Path,
        scene_id: str,
    ) -> None:
        versions_directory = self.safe_path(
            self.scene_directory(project_directory, scene_id) / "versions",
            self.scene_directory(project_directory, scene_id),
        )
        safe_file = self.safe_path(path, versions_directory)
        if safe_file.exists():
            self._verify_owned_file(safe_file, identity, versions_directory)
            safe_file.unlink()

    def prepare_scene(
        self,
        project_directory: Path,
        scene_id: str,
        initial_version: str,
        data: Dict[str, Any],
    ) -> StagedScene:
        """Build a scene and its first immutable snapshot in project-local staging."""
        scenes_directory = self.scenes_directory(project_directory)
        staging_root = self.safe_path(
            scenes_directory / ".staging",
            scenes_directory,
        )
        try:
            staging_root.mkdir(exist_ok=True)
            self.safe_path(staging_root, scenes_directory)
            staging_directory = Path(
                tempfile.mkdtemp(prefix=".scene-stage-", dir=str(staging_root))
            )
            staging_directory = self.safe_path(staging_directory, staging_root)
            stage_info = staging_directory.lstat()
            versions_directory = self.safe_path(
                staging_directory / "versions",
                staging_directory,
            )
            versions_directory.mkdir()
            versions_info = versions_directory.lstat()
            manifest_path = self.safe_path(
                staging_directory / "scene.json",
                staging_directory,
            )
            self._write_new_json(manifest_path, staging_directory, data)
            manifest_info = manifest_path.lstat()
            version_path = self.safe_path(
                versions_directory / "{}.json".format(initial_version),
                versions_directory,
            )
            self._write_new_json(version_path, versions_directory, data)
            version_info = version_path.lstat()
            return StagedScene(
                path=staging_directory,
                directory_info=stage_info,
                versions_directory=versions_directory,
                versions_directory_info=versions_info,
                manifest_path=manifest_path,
                manifest_info=manifest_info,
                initial_version_path=version_path,
                initial_version_info=version_info,
            )
        except (OSError, TypeError, ValueError, SceneStorageError) as error:
            if "staging_directory" in locals() and staging_directory.exists():
                self._cleanup_staged_scene(
                    staging_directory,
                    locals().get("stage_info"),
                    locals().get("versions_directory"),
                    locals().get("versions_info"),
                    locals().get("manifest_path"),
                    locals().get("manifest_info"),
                    locals().get("version_path"),
                    locals().get("version_info"),
                )
            raise SceneStorageError(
                "Could not prepare scene staging: {}".format(error)
            ) from error

    def publish_scene(
        self,
        staged: StagedScene,
        project_directory: Path,
        scene_id: str,
    ) -> Path:
        """Publish one prepared scene directory without overwriting an existing one."""
        target = self.scene_directory(project_directory, scene_id)
        stage = self.safe_path(staged.path, self.scenes_directory(project_directory))
        if target.exists():
            raise SceneStorageError(
                "Scene destination already exists and will not be replaced: "
                "{}".format(scene_id)
            )
        self._verify_owned_directory(
            stage, staged.directory_info, stage.parent
        )
        self.safe_path(target, self.scenes_directory(project_directory))
        try:
            os.rename(str(stage), str(target))
        except OSError as error:
            raise SceneStorageError(
                "Could not publish scene {}: {}".format(scene_id, error)
            ) from error
        staged.published_path = target
        return target

    def cleanup_scene(self, staged: StagedScene, project_directory: Path) -> None:
        """Remove only entries created for this scene and only while identities match."""
        scene_directory = staged.published_path or staged.path
        parent = (
            self.scenes_directory(project_directory)
            if staged.published_path is not None
            else scene_directory.parent
        )
        self._cleanup_staged_scene(
            scene_directory,
            staged.directory_info,
            scene_directory / "versions",
            staged.versions_directory_info,
            scene_directory / "scene.json",
            staged.manifest_info,
            scene_directory
            / "versions"
            / staged.initial_version_path.name,
            staged.initial_version_info,
            parent,
        )

    def list_scene_directories(self, project_directory: Path) -> List[Path]:
        """Return scene directories, excluding index and staging containers."""
        return self._scene_directories(project_directory)

    def list_version_paths(
        self,
        project_directory: Path,
        scene_id: str,
    ) -> List[Path]:
        scene_directory = self.scene_directory(project_directory, scene_id)
        versions_directory = self.safe_path(
            scene_directory / "versions",
            scene_directory,
        )
        if not versions_directory.is_dir():
            raise SceneStorageError(
                "Scene versions directory is missing: {}".format(versions_directory)
            )
        self.safe_path(versions_directory, scene_directory)
        paths = []
        for path in versions_directory.iterdir():
            self.safe_path(path, versions_directory)
            if (
                path.is_file()
                and path.suffix == ".tmp"
                and path.name.startswith(
                    (".scene-tx-", ".scene-version-", ".scene-json-")
                )
            ):
                continue
            if not path.is_file() or path.suffix != ".json":
                raise SceneStorageError(
                    "Unexpected entry in scene versions directory: {}".format(path)
                )
            paths.append(path)
        return paths

    def _scene_directories(self, project_directory: Path) -> List[Path]:
        scenes_directory = self.scenes_directory(project_directory)
        directories = []
        for path in scenes_directory.iterdir():
            self.safe_path(path, scenes_directory)
            if path.name in (".staging", ".transactions"):
                if not path.is_dir():
                    raise SceneStorageError(
                        "Scene internal path is not a directory: {}".format(path)
                    )
                continue
            if path.name == "scene_index.json":
                if path.is_dir():
                    raise SceneStorageError(
                        "Scene index path is not a file: {}".format(path)
                    )
                continue
            if path.is_dir():
                directories.append(path)
            else:
                raise SceneStorageError(
                    "Unexpected file in scenes directory: {}".format(path)
                )
        return directories

    def _read_json(self, path: Path, allowed_root: Path) -> Dict[str, Any]:
        from engine.scene_manager.transactions import strict_json_loads

        safe_file = self.safe_path(path, allowed_root)
        try:
            content = self.read_file_bytes(safe_file, allowed_root)
            data = strict_json_loads(content, str(safe_file))
        except FileNotFoundError as error:
            raise SceneStorageError(
                "Scene data file does not exist: {}".format(safe_file)
            ) from error
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
            raise SceneStorageError(
                "Could not read scene data {}: {}".format(safe_file, error)
            ) from error
        if not isinstance(data, dict):
            raise SceneStorageError(
                "Scene data must contain a JSON object: {}".format(safe_file)
            )
        return data

    def _write_json_atomic(
        self,
        path: Path,
        allowed_root: Path,
        data: Dict[str, Any],
        require_existing: bool,
    ) -> None:
        from engine.scene_manager.transactions import canonical_json_bytes, _sha256

        target = self.safe_path(path, allowed_root)
        payload = canonical_json_bytes(data)
        existing = self.read_file_bytes_optional(target, allowed_root)
        if require_existing:
            if existing is None:
                raise SceneStorageError(
                    "Cannot update a missing scene file: {}".format(target)
                )
            self.replace_bytes_if_hash(
                target,
                allowed_root,
                payload,
                _sha256(existing),
            )
        else:
            if existing is not None:
                raise SceneStorageError(
                    "Scene file already exists; refusing to replace: {}".format(
                        target
                    )
                )
            self.write_new_bytes(target, allowed_root, payload)

    def _write_new_json(
        self,
        path: Path,
        allowed_root: Path,
        data: Dict[str, Any],
    ) -> None:
        from engine.scene_manager.transactions import canonical_json_bytes

        self.write_new_bytes(
            path,
            allowed_root,
            canonical_json_bytes(data),
        )

    def _cleanup_staged_scene(
        self,
        directory: Path,
        directory_info: Optional[os.stat_result],
        versions_directory: Optional[Path],
        versions_directory_info: Optional[os.stat_result],
        manifest_path: Optional[Path],
        manifest_info: Optional[os.stat_result],
        version_path: Optional[Path],
        version_info: Optional[os.stat_result],
        parent: Optional[Path] = None,
    ) -> None:
        if directory_info is None:
            return
        allowed_root = parent or directory.parent
        safe_directory = self.safe_path(directory, allowed_root)
        if not safe_directory.exists():
            return
        self._verify_owned_directory(
            safe_directory, directory_info, allowed_root
        )
        if version_path is not None and version_info is not None:
            safe_version = self.safe_path(version_path, safe_directory)
            if safe_version.exists():
                self._verify_owned_file(
                    safe_version,
                    version_info,
                    versions_directory or safe_directory,
                )
                safe_version.unlink()
        if manifest_path is not None and manifest_info is not None:
            safe_manifest = self.safe_path(manifest_path, safe_directory)
            if safe_manifest.exists():
                self._verify_owned_file(
                    safe_manifest, manifest_info, safe_directory
                )
                safe_manifest.unlink()
        if versions_directory is not None and versions_directory_info is not None:
            safe_versions = self.safe_path(versions_directory, safe_directory)
            if safe_versions.exists():
                self._verify_owned_directory(
                    safe_versions, versions_directory_info, safe_directory
                )
                try:
                    safe_versions.rmdir()
                except OSError as error:
                    raise SceneStorageError(
                        "Scene staging contains entries not owned by this "
                        "operation; left untouched: {}".format(safe_versions)
                    ) from error
        try:
            safe_directory.rmdir()
        except OSError as error:
            raise SceneStorageError(
                "Scene staging contains entries not owned by this operation; "
                "left untouched: {}".format(safe_directory)
            ) from error

    @staticmethod
    def _reject_non_finite_constant(value: str) -> None:
        raise ValueError("Non-finite JSON number is not permitted: {}".format(value))

    @staticmethod
    def _reject_duplicate_object_pairs(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
        record: Dict[str, Any] = {}
        for key, value in pairs:
            if key in record:
                raise ValueError("Duplicate JSON object key: {}".format(key))
            record[key] = value
        return record

    def _verify_open_file(
        self,
        path: Path,
        descriptor: int,
        allowed_root: Path,
        allow_hardlinks: bool = False,
    ) -> None:
        try:
            path_info = path.stat(follow_symlinks=False)
            descriptor_info = os.fstat(descriptor)
        except OSError as error:
            raise SceneStorageError(
                "Could not verify scene file {}: {}".format(path, error)
            ) from error
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if (
            not stat.S_ISREG(descriptor_info.st_mode)
            or stat.S_ISLNK(path_info.st_mode)
            or getattr(path_info, "st_file_attributes", 0) & reparse_flag
            or (path_info.st_nlink != 1 and not allow_hardlinks)
            or not os.path.samestat(path_info, descriptor_info)
        ):
            raise SceneStorageError(
                "Scene file is not a regular, non-reparse file: {}".format(path)
            )
        self.safe_path(path, allowed_root)

    def _verify_owned_file(
        self,
        path: Path,
        identity: os.stat_result,
        allowed_root: Path,
    ) -> None:
        self.safe_path(path, allowed_root)
        try:
            details = path.lstat()
        except OSError as error:
            raise SceneStorageError(
                "Could not inspect owned scene file {}: {}".format(path, error)
            ) from error
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if (
            not stat.S_ISREG(details.st_mode)
            or path.is_symlink()
            or getattr(details, "st_file_attributes", 0) & reparse_flag
            or not os.path.samestat(details, identity)
        ):
            raise SceneStorageError(
                "Scene file changed after creation; left untouched: {}".format(path)
            )

    def _verify_owned_directory(
        self,
        path: Path,
        identity: os.stat_result,
        allowed_root: Path,
    ) -> None:
        self.safe_path(path, allowed_root)
        try:
            details = path.lstat()
        except OSError as error:
            raise SceneStorageError(
                "Could not inspect owned scene directory {}: {}".format(path, error)
            ) from error
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if (
            not stat.S_ISDIR(details.st_mode)
            or path.is_symlink()
            or getattr(details, "st_file_attributes", 0) & reparse_flag
            or not os.path.samestat(details, identity)
        ):
            raise SceneStorageError(
                "Scene directory changed after creation; left untouched: {}".format(
                    path
                )
            )
