"""Public asset registration, search, versioning, and integrity operations."""

import logging
import threading
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Union

from engine.asset_manager.exceptions import (
    AssetCommittedIndexError,
    AssetFileMissingError,
    AssetManagerError,
    AssetNotFoundError,
    AssetValidationError,
    AssetVersionError,
    DuplicateAssetError,
    IndexRebuildError,
)
from engine.asset_manager.index import AssetIndex
from engine.asset_manager.locking import AssetLibraryLock
from engine.asset_manager.models import ASSET_CATEGORIES, Asset, version_key
from engine.asset_manager.repository import AssetRepository
from engine.asset_manager.validator import AssetValidator
from engine.core.config_loader import load_json
from engine.core.error_handler import ConfigurationError
from engine.core.logger import get_logger
from engine.core.path_manager import PathManager

PathInput = Union[str, Path]
_MUTATION_LOCK = threading.RLock()


class AssetManager:
    """Manage immutable, versioned asset records under the studio library."""

    _REGISTRATION_FIELDS = {
        "asset_id",
        "name",
        "category",
        "description",
        "version",
        "metadata",
    }

    def __init__(
        self,
        path_manager: Optional[PathManager] = None,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        if path_manager is None:
            root = PathManager.discover_root()
            paths_file = root / "config" / "settings" / "paths.json"
            path_config = load_json(paths_file, dict)
            path_manager = PathManager(path_config, root=root)
        path_manager.validate_paths()

        self.path_manager = path_manager
        self.root = path_manager.root
        self.asset_library = path_manager.asset_library_dir
        actual_schema_path = (
            Path(__file__).resolve().parents[2]
            / "config"
            / "schemas"
            / "asset.schema.json"
        )
        self.validator = AssetValidator(
            self.root, self.asset_library, actual_schema_path
        )
        self.repository = AssetRepository(self.root, self.asset_library)
        self.index = AssetIndex(self.asset_library / "index.json")
        self.logger = (
            logger
            if logger is not None
            else get_logger(
                "fatimah_studio.asset_manager",
                log_directory=path_manager.logs_dir,
            )
        )

    def register_asset(
        self,
        data: Mapping[str, Any],
        source_path: PathInput,
        preview_path: Optional[PathInput] = None,
    ) -> Asset:
        """Register a new identity and copy its first immutable version."""
        self._validate_registration_fields(data)
        asset_id = data["asset_id"]
        if not isinstance(data["metadata"], dict):
            raise AssetValidationError("Asset field 'metadata' must be an object.")
        with self._mutation_guard():
            existing = [
                asset for asset in self._read_all_assets() if asset.asset_id == asset_id
            ]
            if existing:
                raise DuplicateAssetError(
                    "asset_id '{}' is already registered.".format(asset_id)
                )

            timestamp = self._utc_timestamp()
            candidate = Asset(
                asset_id=data["asset_id"],
                name=data["name"],
                category=data["category"],
                description=data["description"],
                version=data["version"],
                created_at=timestamp,
                updated_at=timestamp,
                file_path=self._placeholder_path(),
                preview_path=None,
                metadata=dict(data["metadata"]),
            )
            self.validator.validate_record(candidate.to_dict())
            source_file = self.validator.resolve_source_file(source_path)
            preview_file = (
                self.validator.resolve_source_file(preview_path, "preview_path")
                if preview_path is not None
                else None
            )
            return self._store_version(candidate, source_file, preview_file)

    def register_version(
        self,
        asset_id: str,
        version: str,
        source_path: PathInput,
        metadata: Optional[Dict[str, Any]] = None,
        preview_path: Optional[PathInput] = None,
        name: Optional[str] = None,
        description: Optional[str] = None,
    ) -> Asset:
        """Add a strictly newer version while retaining all previous versions."""
        with self._mutation_guard():
            matching = [
                asset
                for asset in self._read_all_assets()
                if asset.asset_id == asset_id
            ]
            if not matching:
                raise AssetNotFoundError(
                    "Cannot add a version; asset_id '{}' is not registered.".format(
                        asset_id
                    )
                )

            latest = max(matching, key=lambda asset: version_key(asset.version))
            self._validate_version(version)
            if any(asset.version == version for asset in matching):
                raise AssetVersionError(
                    "Asset {} version {} already exists.".format(asset_id, version)
                )
            if version_key(version) <= version_key(latest.version):
                raise AssetVersionError(
                    "New version {} must be greater than current version {}.".format(
                        version, latest.version
                    )
                )
            if metadata is not None and not isinstance(metadata, dict):
                raise AssetValidationError("Asset field 'metadata' must be an object.")

            candidate = replace(
                latest,
                name=name if name is not None else latest.name,
                description=(
                    description if description is not None else latest.description
                ),
                version=version,
                updated_at=self._utc_timestamp(),
                file_path=self._placeholder_path(),
                preview_path=None,
                metadata=(
                    dict(metadata)
                    if metadata is not None
                    else dict(latest.metadata)
                ),
            )
            self.validator.validate_record(candidate.to_dict())
            source_file = self.validator.resolve_source_file(source_path)
            preview_file = (
                self.validator.resolve_source_file(preview_path, "preview_path")
                if preview_path is not None
                else None
            )
            return self._store_version(candidate, source_file, preview_file)

    def get_asset(self, asset_id: str, version: Optional[str] = None) -> Asset:
        """Read a specific version or the latest registered version."""
        matching = [
            asset
            for asset in self._read_all_assets()
            if asset.asset_id == asset_id
        ]
        if not matching:
            raise AssetNotFoundError(
                "Asset '{}' is not registered.".format(asset_id)
            )
        if version is not None:
            self._validate_version(version)
            for asset in matching:
                if asset.version == version:
                    return asset
            raise AssetNotFoundError(
                "Asset '{}' has no version {}.".format(asset_id, version)
            )
        return max(matching, key=lambda asset: version_key(asset.version))

    def list_versions(self, asset_id: str) -> List[str]:
        """Return registered versions in ascending numeric order."""
        assets = [
            asset
            for asset in self._read_all_assets()
            if asset.asset_id == asset_id
        ]
        if not assets:
            raise AssetNotFoundError(
                "Asset '{}' is not registered.".format(asset_id)
            )
        ordered = sorted(assets, key=lambda item: version_key(item.version))
        return [asset.version for asset in ordered]

    def search(
        self,
        query: Optional[str] = None,
        category: Optional[str] = None,
    ) -> List[Asset]:
        """Search latest asset versions by text and optional category."""
        if category is not None and category not in ASSET_CATEGORIES:
            raise AssetValidationError(
                "Unsupported asset category: {}".format(category)
            )
        if not self.index.exists():
            self.rebuild_index()
        document = self.index.read()
        needle = query.casefold().strip() if query else ""
        results: List[Asset] = []
        for entry in document["assets"]:
            if category is not None and entry["category"] != category:
                continue
            searchable = " ".join(
                (
                    entry["asset_id"],
                    entry["name"],
                    entry["description"],
                )
            ).casefold()
            if needle and needle not in searchable:
                continue
            results.append(
                self.get_asset(entry["asset_id"], entry["latest_version"])
            )
        return results

    def validate_asset(
        self, asset_id: str, version: Optional[str] = None
    ) -> Asset:
        """Validate metadata and require its payload and optional preview to exist."""
        asset = self.get_asset(asset_id, version)
        return self.validator.validate_record(asset.to_dict(), check_files=True)

    def check_integrity(self, asset_id: Optional[str] = None) -> List[str]:
        """Report missing payload or preview files without changing the catalog."""
        assets = self._read_all_assets()
        if asset_id is not None:
            assets = [asset for asset in assets if asset.asset_id == asset_id]
            if not assets:
                raise AssetNotFoundError(
                    "Asset '{}' is not registered.".format(asset_id)
                )

        issues: List[str] = []
        for asset in assets:
            try:
                self.validator.validate_record(asset.to_dict(), check_files=True)
            except AssetFileMissingError as error:
                issues.append(str(error))
        return issues

    def rebuild_index(self) -> Dict[str, Any]:
        """Recreate the central index from every valid version manifest."""
        with self._mutation_guard():
            document = self.index.write(self._read_all_assets())
        self.logger.info(
            "Rebuilt asset index with %d assets.",
            len(document["assets"]),
        )
        return document

    def _store_version(
        self,
        candidate: Asset,
        source_file: Path,
        preview_file: Optional[Path],
    ) -> Asset:
        stored_file_path, stored_preview_path = self.repository.planned_paths(
            candidate, source_file, preview_file
        )
        stored_asset = replace(
            candidate,
            file_path=stored_file_path,
            preview_path=stored_preview_path,
        )
        self.validator.validate_record(stored_asset.to_dict())
        self.repository.save_version(stored_asset, source_file, preview_file)
        try:
            self.validator.validate_record(stored_asset.to_dict(), check_files=True)
            self.index.write(self._read_all_assets())
        except (
            AssetManagerError,
            ConfigurationError,
            OSError,
            TypeError,
            ValueError,
        ) as error:
            raise AssetCommittedIndexError(
                stored_asset.asset_id,
                stored_asset.version,
                error,
            ) from error
        self.logger.info(
            "Registered asset %s version %s.",
            stored_asset.asset_id,
            stored_asset.version,
        )
        return stored_asset

    def _read_all_assets(self) -> List[Asset]:
        assets: List[Asset] = []
        version_directories, diagnostics = self.repository.version_directories()
        seen_versions = set()
        categories_by_id: Dict[str, str] = {}
        for version_directory in version_directories:
            manifest_path = version_directory / "asset.json"
            if not manifest_path.is_file():
                diagnostics.append(
                    "Missing asset manifest: {}".format(manifest_path)
                )
                continue
            try:
                manifest = load_json(manifest_path, dict)
            except ConfigurationError as error:
                diagnostics.append(
                    "Could not load asset manifest {}: {}".format(
                        manifest_path, error
                    )
                )
                continue
            try:
                asset = self.validator.validate_record(manifest)
            except AssetValidationError as error:
                diagnostics.append(
                    "Invalid asset manifest {}: {}".format(manifest_path, error)
                )
                continue
            if self.repository.manifest_path(asset) != manifest_path:
                diagnostics.append(
                    "Asset manifest is stored under a path that does not match its "
                    "category, asset_id, and version: {}".format(manifest_path)
                )
                continue
            prior_category = categories_by_id.get(asset.asset_id)
            if prior_category is not None and prior_category != asset.category:
                diagnostics.append(
                    "asset_id '{}' appears in multiple categories: {} and {}.".format(
                        asset.asset_id, prior_category, asset.category
                    )
                )
                continue
            categories_by_id[asset.asset_id] = asset.category
            version_identity = (asset.asset_id, asset.version)
            if version_identity in seen_versions:
                diagnostics.append(
                    "Duplicate asset_id/version pair: {} {}.".format(
                        asset.asset_id, asset.version
                    )
                )
                continue
            seen_versions.add(version_identity)
            assets.append(asset)
        if diagnostics:
            raise IndexRebuildError(diagnostics)
        return assets

    @contextmanager
    def _mutation_guard(self) -> Iterator[None]:
        with _MUTATION_LOCK:
            with AssetLibraryLock(self.root, self.asset_library):
                self.repository.cleanup_staging()
                yield

    def _validate_registration_fields(self, data: Mapping[str, Any]) -> None:
        if not isinstance(data, Mapping):
            raise AssetValidationError("Registration data must be a mapping.")
        missing = self._REGISTRATION_FIELDS.difference(data)
        unexpected = set(data).difference(self._REGISTRATION_FIELDS)
        if missing:
            raise AssetValidationError(
                "Registration data is missing fields: {}".format(
                    ", ".join(sorted(missing))
                )
            )
        if unexpected:
            raise AssetValidationError(
                "Registration data contains unsupported fields: {}".format(
                    ", ".join(sorted(str(field) for field in unexpected))
                )
            )

    def _validate_version(self, version: str) -> None:
        try:
            self.validator.validate_version(version)
        except AssetValidationError as error:
            raise AssetVersionError(str(error)) from error

    def _placeholder_path(self) -> str:
        return (self.asset_library / ".pending").relative_to(self.root).as_posix()

    @staticmethod
    def _utc_timestamp() -> str:
        return (
            datetime.now(timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
