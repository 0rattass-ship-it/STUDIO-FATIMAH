"""Typed asset records used by the catalog."""

import re
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

_VERSION_PATTERN = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$"
)

ASSET_CATEGORIES: Tuple[str, ...] = (
    "characters",
    "environments",
    "architecture",
    "props",
    "materials",
    "rigs",
    "animations",
    "cameras",
    "lighting",
)


@dataclass(frozen=True)
class Asset:
    """A single immutable metadata snapshot for one asset version."""

    asset_id: str
    name: str
    category: str
    description: str
    version: str
    created_at: str
    updated_at: str
    file_path: str
    metadata: Dict[str, Any]
    preview_path: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-serializable representation of this version."""
        return {
            "asset_id": self.asset_id,
            "name": self.name,
            "category": self.category,
            "description": self.description,
            "version": self.version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "file_path": self.file_path,
            "preview_path": self.preview_path,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Asset":
        """Create an asset record from validated metadata."""
        return cls(
            asset_id=data["asset_id"],
            name=data["name"],
            category=data["category"],
            description=data["description"],
            version=data["version"],
            created_at=data["created_at"],
            updated_at=data["updated_at"],
            file_path=data["file_path"],
            preview_path=data.get("preview_path"),
            metadata=data["metadata"],
        )


def version_key(version: str) -> Tuple[int, int, int]:
    """Convert a validated numeric semantic version to a sortable tuple."""
    match = _VERSION_PATTERN.fullmatch(version)
    if match is None:
        raise ValueError("Invalid numeric semantic version: {}".format(version))
    return int(match.group(1)), int(match.group(2)), int(match.group(3))
