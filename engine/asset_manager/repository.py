"""Versioned filesystem storage for asset metadata and payloads."""

import json
import os
import shutil
import stat
import tempfile
from pathlib import Path
from typing import List, Optional, Tuple, Union

from engine.asset_manager.exceptions import (
    AssetStorageError,
    AssetValidationError,
    AssetVersionError,
)
from engine.asset_manager.models import ASSET_CATEGORIES, Asset, version_key
from engine.core.error_handler import PathValidationError
from engine.core.path_manager import resolve_project_path

PathInput = Union[str, Path]


class AssetRepository:
    """Store each immutable version in its own directory."""

    def __init__(self, root: PathInput, asset_library: PathInput) -> None:
        self.root = Path(root).resolve()
        try:
            self.asset_library = resolve_project_path(
                self.root, asset_library, allowed_root=self.root
            )
        except PathValidationError as error:
            raise AssetValidationError(str(error)) from error

    def version_directory(
        self, asset_id: str, category: str, version: str
    ) -> Path:
        return (
            self.asset_library
            / category
            / asset_id
            / "versions"
            / version
        )

    def manifest_path(self, asset: Asset) -> Path:
        return self.version_directory(
            asset.asset_id, asset.category, asset.version
        ) / "asset.json"

    def planned_paths(
        self,
        asset: Asset,
        source_file: Path,
        preview_file: Optional[Path],
    ) -> Tuple[str, Optional[str]]:
        version_dir = self.version_directory(
            asset.asset_id, asset.category, asset.version
        )
        file_path = self._relative_to_root(
            version_dir / "files" / source_file.name
        )
        preview_path = None
        if preview_file is not None:
            preview_path = self._relative_to_root(
                version_dir / "previews" / preview_file.name
            )
        self._safe(version_dir, self.asset_library)
        return file_path, preview_path

    def save_version(
        self,
        asset: Asset,
        source_file: Path,
        preview_file: Optional[Path] = None,
    ) -> Path:
        """Copy payloads into staging, then publish without replacing a version."""
        target_dir = self._safe(
            self.version_directory(asset.asset_id, asset.category, asset.version),
            self.asset_library,
        )
        if target_dir.exists():
            raise AssetVersionError(
                "Asset version already exists and will not be replaced: {}".format(
                    target_dir
                )
            )

        staging_root = self._safe(self.asset_library / ".staging", self.asset_library)
        try:
            staging_root.mkdir(exist_ok=True)
            self._safe(staging_root, self.asset_library)
            staging_dir = Path(
                tempfile.mkdtemp(prefix="stage-", dir=str(staging_root))
            )
            self._safe(staging_dir, staging_root)
        except (OSError, PathValidationError) as error:
            raise AssetStorageError(
                "Could not prepare storage for asset {} version {}: {}".format(
                    asset.asset_id, asset.version, error
                )
            ) from error

        published = False
        try:
            files_dir = self._safe(staging_dir / "files", staging_root)
            files_dir.mkdir()
            self._copy_payload(source_file, files_dir / source_file.name, staging_root)

            if preview_file is not None:
                previews_dir = self._safe(staging_dir / "previews", staging_root)
                previews_dir.mkdir()
                self._copy_payload(
                    preview_file,
                    previews_dir / preview_file.name,
                    staging_root,
                )

            manifest = self._safe(staging_dir / "asset.json", staging_root)
            with manifest.open("x", encoding="utf-8") as manifest_file:
                json.dump(
                    asset.to_dict(),
                    manifest_file,
                    ensure_ascii=False,
                    indent=2,
                    allow_nan=False,
                )
                manifest_file.write("\n")
                manifest_file.flush()
                os.fsync(manifest_file.fileno())

            target_dir.parent.mkdir(parents=True, exist_ok=True)
            self._safe(target_dir.parent, self.asset_library)
            if target_dir.exists():
                raise AssetVersionError(
                    "Asset version already exists and will not be replaced: {}".format(
                        target_dir
                    )
                )
            self._safe(target_dir, self.asset_library)
            self._safe(staging_dir, staging_root)
            os.rename(str(staging_dir), str(target_dir))
            published = True
        except AssetVersionError:
            raise
        except (OSError, PathValidationError, ValueError, TypeError) as error:
            raise AssetStorageError(
                "Could not store asset {} version {}: {}".format(
                    asset.asset_id, asset.version, error
                )
            ) from error
        finally:
            if not published:
                self._remove_staging_dir(staging_dir, staging_root)
        return target_dir

    def version_directories(self) -> Tuple[List[Path], List[str]]:
        """Return version folders and diagnostics for incomplete catalog entries."""
        directories: List[Path] = []
        diagnostics: List[str] = []
        for category in ASSET_CATEGORIES:
            category_dir = self.asset_library / category
            try:
                self._safe(category_dir, self.asset_library)
            except AssetValidationError as error:
                diagnostics.append(str(error))
                continue
            if not category_dir.exists():
                continue
            if not category_dir.is_dir():
                diagnostics.append(
                    "Asset category path is not a directory: {}".format(category_dir)
                )
                continue

            for asset_dir in sorted(category_dir.iterdir()):
                try:
                    self._safe(asset_dir, self.asset_library)
                except AssetValidationError as error:
                    diagnostics.append(str(error))
                    continue
                if not asset_dir.is_dir():
                    diagnostics.append(
                        "Unexpected non-directory in asset category: {}".format(
                            asset_dir
                        )
                    )
                    continue
                versions_dir = asset_dir / "versions"
                try:
                    self._safe(versions_dir, self.asset_library)
                except AssetValidationError as error:
                    diagnostics.append(str(error))
                    continue
                if not versions_dir.exists():
                    diagnostics.append(
                        "Asset directory is missing its versions folder: {}".format(
                            asset_dir
                        )
                    )
                    continue
                if not versions_dir.is_dir():
                    diagnostics.append(
                        "Versions path is not a directory: {}".format(versions_dir)
                    )
                    continue

                for version_dir in sorted(versions_dir.iterdir()):
                    if version_dir.name.startswith(".staging-"):
                        continue
                    try:
                        self._safe(version_dir, self.asset_library)
                    except AssetValidationError as error:
                        diagnostics.append(str(error))
                        continue
                    if not version_dir.is_dir():
                        diagnostics.append(
                            "Unexpected file in versions directory: {}".format(
                                version_dir
                            )
                        )
                        continue
                    try:
                        version_key(version_dir.name)
                    except ValueError:
                        diagnostics.append(
                            "Unexpected non-version directory: {}".format(version_dir)
                        )
                        continue
                    manifest = version_dir / "asset.json"
                    try:
                        self._safe(manifest, self.asset_library)
                    except AssetValidationError as error:
                        diagnostics.append(str(error))
                        continue
                    directories.append(version_dir)
        return directories, diagnostics

    def manifest_paths(self) -> List[Path]:
        """List existing manifest files without treating staging as versions."""
        directories, diagnostics = self.version_directories()
        if diagnostics:
            raise AssetValidationError("; ".join(diagnostics))
        manifests: List[Path] = []
        for directory in directories:
            manifest = self._safe(directory / "asset.json", self.asset_library)
            if manifest.is_file():
                manifests.append(manifest)
        return manifests

    def cleanup_staging(self) -> None:
        """Remove only known staging directories while the library lock is held."""
        staging_root = self._safe(
            self.asset_library / ".staging", self.asset_library
        )
        if staging_root.exists():
            if not staging_root.is_dir():
                raise AssetStorageError(
                    "Staging path is not a directory: {}".format(staging_root)
                )
            for child in sorted(staging_root.iterdir()):
                if not child.name.startswith("stage-") or not child.is_dir():
                    raise AssetStorageError(
                        "Unrecognized entry in staging directory; left untouched: "
                        "{}".format(child)
                    )
                self._remove_staging_dir(child, staging_root)

        for category in ASSET_CATEGORIES:
            category_dir = self._safe(
                self.asset_library / category, self.asset_library
            )
            if not category_dir.is_dir():
                continue
            for asset_dir in sorted(category_dir.iterdir()):
                asset_dir = self._safe(asset_dir, self.asset_library)
                versions_dir = asset_dir / "versions"
                versions_dir = self._safe(versions_dir, self.asset_library)
                if not versions_dir.is_dir():
                    continue
                for child in sorted(versions_dir.iterdir()):
                    if child.name.startswith(".staging-"):
                        self._remove_staging_dir(child, versions_dir)

    def _copy_payload(
        self,
        source: Path,
        destination: Path,
        staging_root: Path,
    ) -> None:
        source_path = self._safe(source, self.root)
        destination_path = self._safe(destination, staging_root)
        try:
            with source_path.open("rb") as source_file:
                self._verify_open_file(source_path, source_file.fileno())
                with destination_path.open("xb") as destination_file:
                    self._safe(destination_path, staging_root)
                    self._verify_open_file(
                        destination_path, destination_file.fileno()
                    )
                    shutil.copyfileobj(source_file, destination_file)
                    destination_file.flush()
                    os.fsync(destination_file.fileno())
        except (OSError, PathValidationError) as error:
            raise AssetStorageError(
                "Could not safely copy asset payload {}: {}".format(source, error)
            ) from error

    def _remove_staging_dir(self, path: Path, allowed_root: Path) -> None:
        staging_dir = self._safe(path, allowed_root)
        if not staging_dir.exists():
            return
        if not staging_dir.is_dir():
            raise AssetStorageError(
                "Staging entry is not a directory; left untouched: {}".format(
                    staging_dir
                )
            )
        pending = [staging_dir]
        while pending:
            current = self._safe(pending.pop(), allowed_root)
            try:
                details = current.lstat()
            except OSError as error:
                raise AssetStorageError(
                    "Could not inspect staging entry {}: {}".format(current, error)
                ) from error
            reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            if current.is_symlink() or (
                getattr(details, "st_file_attributes", 0) & reparse_flag
            ):
                raise AssetStorageError(
                    "Staging contains a reparse point; left untouched: {}".format(
                        current
                    )
                )
            if stat.S_ISDIR(details.st_mode):
                try:
                    pending.extend(current.iterdir())
                except OSError as error:
                    raise AssetStorageError(
                        "Could not inspect staging directory {}: {}".format(
                            current, error
                        )
                    ) from error
        try:
            shutil.rmtree(staging_dir)
        except OSError as error:
            raise AssetStorageError(
                "Could not remove orphan staging directory {}: {}".format(
                    staging_dir, error
                )
            ) from error

    def _verify_open_file(self, path: Path, descriptor: int) -> None:
        safe_path = self._safe(path, self.root)
        try:
            path_info = safe_path.lstat()
            descriptor_info = os.fstat(descriptor)
        except OSError as error:
            raise AssetValidationError(
                "Could not verify opened asset file {}: {}".format(path, error)
            ) from error
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if (
            not stat.S_ISREG(descriptor_info.st_mode)
            or getattr(path_info, "st_file_attributes", 0) & reparse_flag
            or not os.path.samestat(path_info, descriptor_info)
        ):
            raise AssetValidationError(
                "Opened asset file changed or is a reparse point: {}".format(path)
            )

    def _safe(self, path: Path, allowed_root: Path) -> Path:
        try:
            return resolve_project_path(
                self.root,
                path,
                allowed_root=allowed_root,
            )
        except PathValidationError as error:
            raise AssetValidationError(str(error)) from error

    def _relative_to_root(self, path: Path) -> str:
        try:
            return path.relative_to(self.root).as_posix()
        except ValueError as error:
            raise AssetValidationError(
                "Managed asset path is outside the studio root: {}".format(path)
            ) from error
