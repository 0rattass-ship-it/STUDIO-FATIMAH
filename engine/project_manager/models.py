"""Typed project records and the standard on-disk project layout."""

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

PRODUCTION_TYPES: Tuple[str, ...] = ("nouno_kids", "fatimah_cinema")
PROJECT_FOLDERS: Tuple[str, ...] = (
    "scenes",
    "episodes",
    "assets",
    "renders",
    "previews",
    "exports",
    "data",
    "logs",
    "shots",
    "local_overrides",
)


@dataclass(frozen=True)
class ProjectAsset:
    """A pinned reference to one immutable Asset Manager version."""

    asset_id: str
    version: str

    def to_dict(self) -> Dict[str, str]:
        return {"asset_id": self.asset_id, "version": self.version}

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ProjectAsset":
        return cls(asset_id=data["asset_id"], version=data["version"])


@dataclass(frozen=True)
class LocalOverride:
    """A local copy and its immutable source identity and integrity hashes."""

    override_id: str
    source_asset_id: str
    source_version: str
    original_filename: str
    source_path: Optional[str]
    file_path: str
    created_at: str
    source_sha256: str
    override_sha256: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "override_id": self.override_id,
            "source_asset_id": self.source_asset_id,
            "source_version": self.source_version,
            "original_filename": self.original_filename,
            "source_path": self.source_path,
            "file_path": self.file_path,
            "created_at": self.created_at,
            "source_sha256": self.source_sha256,
            "override_sha256": self.override_sha256,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "LocalOverride":
        return cls(
            override_id=data["override_id"],
            source_asset_id=data["source_asset_id"],
            source_version=data["source_version"],
            original_filename=data["original_filename"],
            source_path=data.get("source_path"),
            file_path=data["file_path"],
            created_at=data["created_at"],
            source_sha256=data["source_sha256"],
            override_sha256=data["override_sha256"],
        )


@dataclass(frozen=True)
class Project:
    """A validated project manifest; edits are persisted through ProjectManager."""

    project_id: str
    name: str
    production_type: str
    description: str
    created_at: str
    updated_at: str
    project_version: str
    production_settings: Dict[str, Any]
    status: str
    assets: Tuple[ProjectAsset, ...]
    local_overrides: Tuple[LocalOverride, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "project_id": self.project_id,
            "name": self.name,
            "production_type": self.production_type,
            "description": self.description,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "project_version": self.project_version,
            "production_settings": deepcopy(self.production_settings),
            "status": self.status,
            "assets": [asset.to_dict() for asset in self.assets],
            "local_overrides": [
                override.to_dict() for override in self.local_overrides
            ],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Project":
        return cls(
            project_id=data["project_id"],
            name=data["name"],
            production_type=data["production_type"],
            description=data["description"],
            created_at=data["created_at"],
            updated_at=data["updated_at"],
            project_version=data["project_version"],
            production_settings=deepcopy(data["production_settings"]),
            status=data["status"],
            assets=tuple(ProjectAsset.from_dict(item) for item in data["assets"]),
            local_overrides=tuple(
                LocalOverride.from_dict(item) for item in data["local_overrides"]
            ),
        )
