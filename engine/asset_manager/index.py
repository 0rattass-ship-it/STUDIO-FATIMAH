"""Atomic persistence and rebuilding of the central asset index."""

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from engine.asset_manager.exceptions import AssetIndexError, AssetValidationError
from engine.asset_manager.models import ASSET_CATEGORIES, Asset, version_key
from engine.core.config_loader import load_json
from engine.core.error_handler import ConfigurationError, PathValidationError
from engine.core.path_manager import resolve_project_path


class AssetIndex:
    """Maintain an index derived from the version manifests."""

    SCHEMA_VERSION = 1

    def __init__(self, path: Path) -> None:
        requested_path = Path(path)
        try:
            project_root = requested_path.parent.parent
            self.path = resolve_project_path(
                project_root,
                requested_path,
                allowed_root=requested_path.parent,
            )
        except PathValidationError as error:
            raise AssetIndexError(
                "Asset index path is unsafe: {}".format(error)
            ) from error

    def build_document(self, assets: Iterable[Asset]) -> Dict[str, Any]:
        grouped: Dict[str, List[Asset]] = {}
        for asset in assets:
            grouped.setdefault(asset.asset_id, []).append(asset)

        entries: List[Dict[str, Any]] = []
        for asset_id in sorted(grouped):
            versions = grouped[asset_id]
            categories = {asset.category for asset in versions}
            if len(categories) != 1:
                raise AssetValidationError(
                    "Asset '{}' appears in multiple categories.".format(asset_id)
                )
            version_names = [asset.version for asset in versions]
            if len(set(version_names)) != len(version_names):
                raise AssetValidationError(
                    "Asset '{}' contains duplicate version records.".format(asset_id)
                )

            ordered_versions = sorted(
                versions, key=lambda asset: version_key(asset.version)
            )
            latest = ordered_versions[-1]
            entries.append(
                {
                    "asset_id": asset_id,
                    "category": latest.category,
                    "name": latest.name,
                    "description": latest.description,
                    "latest_version": latest.version,
                    "versions": [asset.version for asset in ordered_versions],
                }
            )
        return {"schema_version": self.SCHEMA_VERSION, "assets": entries}

    def write(self, assets: Iterable[Asset]) -> Dict[str, Any]:
        """Atomically replace the derived index without touching version records."""
        self._validate_path()
        document = self.build_document(assets)
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                prefix=".asset-index-",
                suffix=".tmp",
                dir=str(self.path.parent),
                delete=False,
            ) as temporary_file:
                temporary_path = Path(temporary_file.name)
                json.dump(
                    document,
                    temporary_file,
                    ensure_ascii=False,
                    indent=2,
                    allow_nan=False,
                )
                temporary_file.write("\n")
                temporary_file.flush()
                os.fsync(temporary_file.fileno())
            self._validate_path()
            if temporary_path is not None:
                self._validate_path(temporary_path)
            os.replace(str(temporary_path), str(self.path))
            temporary_path = None
        except (OSError, ValueError, TypeError) as error:
            raise AssetIndexError(
                "Could not write asset index {}: {}".format(self.path, error)
            ) from error
        finally:
            if temporary_path is not None and temporary_path.exists():
                try:
                    temporary_path.unlink()
                except OSError as error:
                    raise AssetIndexError(
                        "Could not remove temporary asset index {}: {}".format(
                            temporary_path, error
                        )
                    ) from error
        return document

    def read(self) -> Dict[str, Any]:
        """Read and validate the shape of the existing index."""
        self._validate_path()
        if not self.path.is_file():
            raise AssetIndexError(
                "Asset index does not exist; rebuild it before reading: {}".format(
                    self.path
                )
            )
        try:
            document = load_json(self.path, dict)
        except ConfigurationError as error:
            raise AssetIndexError(
                "Could not read asset index {}: {}".format(self.path, error)
            ) from error

        if (
            not isinstance(document, dict)
            or document.get("schema_version") != self.SCHEMA_VERSION
            or not isinstance(document.get("assets"), list)
        ):
            raise AssetIndexError(
                "Asset index has an unsupported or invalid structure: {}".format(
                    self.path
                )
            )
        self._validate_entries(document["assets"])
        return document

    def exists(self) -> bool:
        """Check for an index file only after validating its path boundary."""
        self._validate_path()
        return self.path.is_file()

    def _validate_path(self, path: Optional[Path] = None) -> None:
        candidate = self.path if path is None else path
        try:
            resolve_project_path(
                self.path.parents[1],
                candidate,
                allowed_root=self.path.parent,
            )
        except PathValidationError as error:
            raise AssetIndexError(
                "Asset index path is unsafe: {}".format(error)
            ) from error

    @staticmethod
    def _validate_entries(entries: List[Any]) -> None:
        seen_ids = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise AssetIndexError("Asset index entries must be JSON objects.")
            required = {
                "asset_id",
                "category",
                "name",
                "description",
                "latest_version",
                "versions",
            }
            if not required.issubset(entry):
                raise AssetIndexError(
                    "Asset index entry is missing required fields."
                )
            if (
                not isinstance(entry["asset_id"], str)
                or re.fullmatch(
                    r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", entry["asset_id"]
                )
                is None
                or not isinstance(entry["category"], str)
                or entry["category"] not in ASSET_CATEGORIES
                or not isinstance(entry["name"], str)
                or not isinstance(entry["description"], str)
                or not isinstance(entry["latest_version"], str)
                or not isinstance(entry["versions"], list)
                or not all(isinstance(version, str) for version in entry["versions"])
            ):
                raise AssetIndexError("Asset index entry contains invalid values.")
            if entry["asset_id"] in seen_ids:
                raise AssetIndexError(
                    "Asset index contains duplicate asset_id: {}".format(
                        entry["asset_id"]
                    )
                )
            seen_ids.add(entry["asset_id"])
            if entry["latest_version"] not in entry["versions"]:
                raise AssetIndexError(
                    "Asset index latest_version is not in its version history."
                )
            try:
                version_keys = [version_key(version) for version in entry["versions"]]
            except ValueError as error:
                raise AssetIndexError(
                    "Asset index contains an invalid version: {}".format(error)
                ) from error
            if not version_keys or max(version_keys) != version_key(
                entry["latest_version"]
            ):
                raise AssetIndexError(
                    "Asset index latest_version is not the newest version."
                )
