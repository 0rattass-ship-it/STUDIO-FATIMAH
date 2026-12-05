"""Errors raised by the asset manager."""

from typing import Iterable

from engine.core.error_handler import EngineError


class AssetManagerError(EngineError):
    """Base class for expected asset-management errors."""


class AssetValidationError(AssetManagerError):
    """Raised when asset metadata or a path fails validation."""


class AssetFileMissingError(AssetValidationError):
    """Raised when a registered asset file is missing."""


class AssetNotFoundError(AssetManagerError):
    """Raised when an asset or version cannot be found."""


class DuplicateAssetError(AssetManagerError):
    """Raised when a new asset reuses an existing asset_id."""


class AssetVersionError(AssetManagerError):
    """Raised when an asset version is invalid or already registered."""


class AssetLockError(AssetManagerError):
    """Raised when the cross-process asset-library lock cannot be acquired."""


class AssetStorageError(AssetManagerError):
    """Raised when an asset version cannot be stored safely."""


class AssetIndexError(AssetManagerError):
    """Raised when the central asset index cannot be read or written."""


class IndexRebuildError(AssetIndexError):
    """Raised when manifests prevent a complete, safe index rebuild."""

    def __init__(self, diagnostics: Iterable[str]) -> None:
        self.diagnostics = tuple(diagnostics)
        super().__init__(
            "Asset index rebuild was not committed. Repair the reported manifests "
            "and retry with rebuild_index(): {}".format(
                "; ".join(str(item) for item in self.diagnostics)
            )
        )


class AssetCommittedIndexError(AssetIndexError):
    """Raised when an asset is saved but the derived index update fails."""

    def __init__(self, asset_id: str, version: str, cause: Exception) -> None:
        self.asset_id = asset_id
        self.version = version
        super().__init__(
            "Asset {} version {} was saved, but post-save validation or index "
            "update failed: {}. Retry with rebuild_index().".format(
                asset_id, version, cause
            )
        )
