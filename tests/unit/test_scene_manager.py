"""Isolated Scene Manager tests using temporary project roots."""

import json
import logging
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest import mock

from engine.asset_manager import AssetManager
from engine.core.path_manager import PathManager
from engine.project_manager import (
    ProjectArchivedError,
    ProjectManager,
)
from engine.scene_manager import (
    SceneConflictError,
    SceneIntegrityError,
    SceneManager,
    SceneNotFoundError,
    SceneRecoveryPendingError,
    SceneStorageError,
    SceneValidationError,
)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_PATH_CONFIG = {
    "config": "config",
    "asset_library": "asset_library",
    "projects": "projects",
    "output": "output",
    "logs": "logs",
}


class SceneManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="scene-manager-test-",
            dir=str(_PROJECT_ROOT / "tests"),
        )
        self.root = Path(self.temporary_directory.name)
        for folder in ("config", "asset_library", "projects", "output", "logs"):
            (self.root / folder).mkdir()
        (self.root / "projects" / "nouno_kids").mkdir()
        (self.root / "projects" / "fatimah_cinema").mkdir()

        self.path_manager = PathManager(_PATH_CONFIG, root=self.root)
        project_logger = logging.getLogger(
            "scene-test-project-{}".format(uuid.uuid4())
        )
        project_logger.addHandler(logging.NullHandler())
        asset_logger = logging.getLogger(
            "scene-test-assets-{}".format(uuid.uuid4())
        )
        asset_logger.addHandler(logging.NullHandler())
        asset_manager = AssetManager(
            path_manager=self.path_manager,
            logger=asset_logger,
        )
        self.project_manager = ProjectManager(
            path_manager=self.path_manager,
            asset_manager=asset_manager,
            logger=project_logger,
        )
        scene_logger = logging.getLogger(
            "scene-test-manager-{}".format(uuid.uuid4())
        )
        scene_logger.addHandler(logging.NullHandler())
        self.manager = SceneManager(
            project_manager=self.project_manager,
            logger=scene_logger,
        )
        self.project = self.project_manager.create_project(
            "Isolated scene test",
            "nouno_kids",
        )
        self.project_directory = self.project_manager.repository.project_directory(
            self.project.project_id,
            self.project.production_type,
        )

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_create_read_update_and_preserve_immutable_versions(self) -> None:
        scene = self.manager.create_scene(
            self.project.project_id,
            "Opening",
            description="Opening scene",
            settings={"fps": 24},
        )

        self.assertEqual(scene.version, "0.1.0")
        self.assertEqual(self.manager.get_scene(self.project.project_id, scene.scene_id), scene)
        self.assertEqual(
            self.manager.list_scene_versions(self.project.project_id, scene.scene_id),
            ["0.1.0"],
        )

        updated = self.manager.update_scene(
            self.project.project_id,
            scene.scene_id,
            {"name": "Opening revised", "settings": {"fps": 30}},
            expected_version=scene.version,
        )

        self.assertEqual(updated.version, "0.1.1")
        self.assertEqual(updated.settings, {"fps": 30})
        self.assertEqual(
            self.manager.get_scene_version(
                self.project.project_id,
                scene.scene_id,
                "0.1.0",
            ),
            scene,
        )
        self.assertEqual(
            self.manager.list_scene_versions(self.project.project_id, scene.scene_id),
            ["0.1.0", "0.1.1"],
        )

    def test_rejects_invalid_data_and_path_traversal(self) -> None:
        with self.assertRaises(SceneValidationError):
            self.manager.create_scene(self.project.project_id, "")
        with self.assertRaises(SceneValidationError):
            self.manager.get_scene(self.project.project_id, "..\\outside")

        scene = self.manager.create_scene(self.project.project_id, "Valid")
        manifest_path = (
            self.project_directory
            / "scenes"
            / scene.scene_id
            / "scene.json"
        )
        document = json.loads(manifest_path.read_text(encoding="utf-8"))
        document["unexpected"] = True
        manifest_path.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaises(SceneIntegrityError):
            self.manager.get_scene(self.project.project_id, scene.scene_id)

    def test_archived_projects_and_archived_scenes_are_read_only(self) -> None:
        scene = self.manager.create_scene(self.project.project_id, "Read only")
        self.project_manager.archive_project(self.project.project_id)

        with self.assertRaises(ProjectArchivedError):
            self.manager.update_scene(
                self.project.project_id,
                scene.scene_id,
                {"name": "Rejected"},
                expected_version=scene.version,
            )

        active_project = self.project_manager.create_project(
            "Scene archive test",
            "fatimah_cinema",
        )
        archived_scene = self.manager.create_scene(
            active_project.project_id,
            "Archive this",
        )
        archived_scene = self.manager.archive_scene(
            active_project.project_id,
            archived_scene.scene_id,
            expected_version=archived_scene.version,
        )
        self.assertEqual(archived_scene.status, "archived")
        with self.assertRaises(SceneConflictError):
            self.manager.update_scene(
                active_project.project_id,
                archived_scene.scene_id,
                {"name": "Not allowed"},
                expected_version=archived_scene.version,
            )
        self.assertEqual(self.manager.list_scenes(active_project.project_id), [])
        self.assertEqual(
            self.manager.list_scenes(
                active_project.project_id,
                include_archived=True,
            ),
            [archived_scene],
        )
        self.assertEqual(
            self.manager.get_scene(
                active_project.project_id,
                archived_scene.scene_id,
            ).status,
            "archived",
        )

    def test_scene_data_is_isolated_between_projects(self) -> None:
        scene_id = str(uuid.uuid4())
        other_project = self.project_manager.create_project(
            "Independent project",
            "fatimah_cinema",
        )
        first = self.manager.create_scene(
            self.project.project_id,
            "First",
            scene_id=scene_id,
        )
        second = self.manager.create_scene(
            other_project.project_id,
            "Second",
            scene_id=scene_id,
        )

        self.assertNotEqual(first.name, second.name)
        self.assertEqual(
            self.manager.get_scene(self.project.project_id, scene_id).name,
            "First",
        )
        self.assertEqual(
            self.manager.get_scene(other_project.project_id, scene_id).name,
            "Second",
        )
        with self.assertRaises(SceneNotFoundError):
            self.manager.get_scene(self.project.project_id, str(uuid.uuid4()))

    def test_failed_manifest_write_keeps_committed_journal_for_forward_recovery(self) -> None:
        scene = self.manager.create_scene(self.project.project_id, "Stable")
        scene_path = (
            self.project_directory / "scenes" / scene.scene_id / "scene.json"
        )
        original_snapshot = (
            self.project_directory
            / "scenes"
            / scene.scene_id
            / "versions"
            / "{}.json".format(scene.version)
        )
        original_snapshot_bytes = original_snapshot.read_bytes()
        original_replace = self.manager.repository.replace_bytes_if_hash

        def fail_manifest_write(path, allowed_root, data, expected_hash):
            if Path(path).name == "scene.json":
                raise SceneStorageError("injected manifest replacement failure")
            return original_replace(path, allowed_root, data, expected_hash)

        with mock.patch.object(
            self.manager.repository,
            "replace_bytes_if_hash",
            side_effect=fail_manifest_write,
        ):
            with self.assertRaises(SceneRecoveryPendingError):
                self.manager.update_scene(
                    self.project.project_id,
                    scene.scene_id,
                    {"name": "Forward recovered"},
                    expected_version=scene.version,
                )

        transaction_directory = self.project_directory / "scenes" / ".transactions"
        self.assertTrue(any(transaction_directory.glob("*.json")))
        updated = self.manager.get_scene(self.project.project_id, scene.scene_id)
        self.assertEqual(updated.name, "Forward recovered")
        self.assertEqual(updated.version, "0.1.1")
        self.assertEqual(
            self.manager.list_scene_versions(
                self.project.project_id,
                scene.scene_id,
            ),
            ["0.1.0", "0.1.1"],
        )
        self.assertEqual(original_snapshot.read_bytes(), original_snapshot_bytes)
        self.assertEqual(
            scene_path.read_bytes(),
            (
                self.project_directory
                / "scenes"
                / scene.scene_id
                / "versions"
                / "0.1.1.json"
            ).read_bytes(),
        )
        self.assertFalse(any(transaction_directory.glob("*.json")))

    def test_failed_scene_index_write_recovers_committed_creation(self) -> None:
        staging_root = self.project_directory / "scenes" / ".staging"
        staging_root.mkdir()
        unrelated_file = staging_root / "preserve.txt"
        unrelated_file.write_text("unowned", encoding="utf-8")
        original_write = self.manager.repository.write_new_bytes

        def fail_index_write(path, allowed_root, data):
            if Path(path).name == "scene_index.json":
                raise SceneStorageError("injected index publication failure")
            return original_write(path, allowed_root, data)

        with mock.patch.object(
            self.manager.repository,
            "write_new_bytes",
            side_effect=fail_index_write,
        ):
            with self.assertRaises(SceneRecoveryPendingError):
                self.manager.create_scene(self.project.project_id, "Forward recovered")

        self.assertEqual(unrelated_file.read_text(encoding="utf-8"), "unowned")
        self.assertTrue(
            any(
                (self.project_directory / "scenes" / ".transactions").glob("*.json")
            )
        )
        scenes = self.manager.list_scenes(self.project.project_id)
        self.assertEqual([scene.name for scene in scenes], ["Forward recovered"])
        self.assertEqual(list(staging_root.iterdir()), [unrelated_file])

    def test_threaded_updates_with_same_expected_version_conflict(self) -> None:
        scene = self.manager.create_scene(
            self.project.project_id,
            "Concurrent",
            settings={"initial": True},
        )
        barrier = threading.Barrier(3)
        errors = []
        successes = []

        def update(key: str) -> None:
            try:
                barrier.wait(timeout=5.0)
                result = self.manager.update_scene(
                    self.project.project_id,
                    scene.scene_id,
                    {"settings": {key: True}},
                    expected_version=scene.version,
                )
                successes.append(result)
            except Exception as error:
                errors.append(error)

        workers = [
            threading.Thread(target=update, args=("first",)),
            threading.Thread(target=update, args=("second",)),
        ]
        for worker in workers:
            worker.start()
        barrier.wait(timeout=5.0)
        for worker in workers:
            worker.join(timeout=10.0)

        self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], SceneConflictError)
        current = self.manager.get_scene(self.project.project_id, scene.scene_id)
        self.assertEqual(current.version, "0.1.1")
        self.assertEqual(current.settings["initial"], True)
        self.assertEqual(len(current.settings), 2)
        self.assertEqual(
            self.manager.list_scene_versions(
                self.project.project_id,
                scene.scene_id,
            ),
            ["0.1.0", "0.1.1"],
        )

    def test_reorder_and_rebuild_index_preserve_scene_records(self) -> None:
        first = self.manager.create_scene(self.project.project_id, "First")
        second = self.manager.create_scene(self.project.project_id, "Second")
        reordered = self.manager.reorder_scenes(
            self.project.project_id,
            [second.scene_id, first.scene_id],
        )
        self.assertEqual([scene.scene_id for scene in reordered], [second.scene_id, first.scene_id])

        index_path = self.project_directory / "scenes" / "scene_index.json"
        index_path.write_text("{", encoding="utf-8")
        with self.assertRaises(SceneIntegrityError):
            self.manager.list_scenes(self.project.project_id)
        rebuilt = self.manager.rebuild_index(
            self.project.project_id,
            scene_order=[second.scene_id, first.scene_id],
        )
        self.assertEqual({scene.scene_id for scene in rebuilt}, {first.scene_id, second.scene_id})
        self.assertEqual(self.manager.check_integrity(self.project.project_id), ())

    def test_rebuild_refuses_missing_manifest_without_replacing_bad_index(self) -> None:
        scene = self.manager.create_scene(self.project.project_id, "Missing manifest")
        index_path = self.project_directory / "scenes" / "scene_index.json"
        index_path.write_text("corrupt", encoding="utf-8")
        manifest_path = (
            self.project_directory / "scenes" / scene.scene_id / "scene.json"
        )
        manifest_path.unlink()

        with self.assertRaises(SceneIntegrityError):
            self.manager.rebuild_index(self.project.project_id)
        self.assertEqual(index_path.read_text(encoding="utf-8"), "corrupt")

    def test_integrity_reports_missing_immutable_snapshot(self) -> None:
        scene = self.manager.create_scene(self.project.project_id, "Version check")
        version_path = (
            self.project_directory
            / "scenes"
            / scene.scene_id
            / "versions"
            / "0.1.0.json"
        )
        version_path.unlink()

        issues = self.manager.check_integrity(self.project.project_id)
        self.assertTrue(any("no immutable snapshot" in issue for issue in issues))


if __name__ == "__main__":
    unittest.main()
