"""Typed scene records managed independently from project and asset manifests."""

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Dict


@dataclass(frozen=True)
class Scene:
    """A validated scene snapshot; persistent changes go through SceneManager."""

    scene_id: str
    project_id: str
    name: str
    description: str
    created_at: str
    updated_at: str
    version: str
    status: str
    settings: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        """Return a detached JSON-compatible scene record."""
        return {
            "scene_id": self.scene_id,
            "project_id": self.project_id,
            "name": self.name,
            "description": self.description,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "version": self.version,
            "status": self.status,
            "settings": deepcopy(self.settings),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Scene":
        """Create a typed scene from validated data."""
        return cls(
            scene_id=data["scene_id"],
            project_id=data["project_id"],
            name=data["name"],
            description=data["description"],
            created_at=data["created_at"],
            updated_at=data["updated_at"],
            version=data["version"],
            status=data["status"],
            settings=deepcopy(data["settings"]),
        )
