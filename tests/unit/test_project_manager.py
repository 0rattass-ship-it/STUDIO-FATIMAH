"""Unit tests for Project Manager v0.1 using isolated project roots."""

import hashlib
import json
import logging
import multiprocessing
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from engine.asset_manager import AssetManager
from engine.asset_manager.models import Asset
from engine.core.error_handler import PathValidationError
from engine.core.path_manager import PathManager
from engine.project_manager import (
    DuplicateProjectIdError,
    ProjectArchivedError,
    ProjectAssetError,
    ProjectConflictError,
    ProjectManager,
    ProjectStorageError,
    ProjectValidationError,
)
from engine.project_manager.locking import ProjectLibraryLock, ProjectLockError
from engine.project_manager.validator import ProjectValidator


_PATH_CONFIG = {
    "config": "config",
    "asset_library": "asset_library",
    "projects": "projects",
    "output": "output",
    "logs": "logs",
}
_ASSET_CATEGORIES = (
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


def _process_project_manager(root: str) -> ProjectManager:
    project_root = Path(root)
    path_manager = PathManager(_PATH_CONFIG, root=project_root)
    logger = logging.getLogger("project-manager-process")
    logger.addHandler(logging.NullHandler())
    asset_logger = logging.getLogger("project-manager-process-assets")
    asset_logger.addHandler(logging.NullHandler())
    asset_manager = AssetManager(path_manager=path_manager, logger=asset_logger)
    return ProjectManager(
        path_manager=path_manager,
        asset_manager=asset_manager,
        logger=logger,
    )


def _create_project_process(root: str, project_id: str, queue) -> None:
    try:
        manager = _process_project_manager(root)
        manager.create_project(
            "Concurrent project",
            "nouno_kids",
            project_id=project_id,
        )
    except DuplicateProjectIdError:
        queue.put("duplicate")
    except Exception as error:
        queue.put("error: {}".format(error))
    else:
        queue.put("created")


def _update_project_setting_process(
    root: str,
    project_id: str,
    key: str,
    value: str,
    queue,
) -> None:
    try:
        manager = _process_project_manager(root)
        manager.update_production_settings(project_id, {key: value})
    except Exception as error:
        queue.put("error: {}".format(error))
    else:
        queue.put("updated")


def _hold_project_lock_process(
    root: str,
    acquired_event,
    release_event,
    released_event,
    result_queue,
) -> None:
    try:
        with ProjectLibraryLock(
            root,
            Path(root) / "projects",
            timeout=8.0,
        ):
            acquired_event.set()
            if not release_event.wait(12.0):
                result_queue.put("holder release timed out")
                return
        released_event.set()
    except Exception as error:
        result_queue.put("holder error: {}".format(error))


def _contend_for_project_lock_process(
    root: str,
    holder_acquired_event,
    retry_event,
    acquired_event,
    result_queue,
) -> None:
    if not holder_acquired_event.wait(8.0):
        result_queue.put("holder did not acquire lock")
        return

    result_queue.put("second attempting")
    try:
        with ProjectLibraryLock(
            root,
            Path(root) / "projects",
            timeout=0.6,
        ):
            result_queue.put("second acquired before release")
            return
    except ProjectLockError as error:
        if "Timed out waiting" not in str(error):
            result_queue.put("second lock error: {}".format(error))
            return

    result_queue.put("second blocked")
    if not retry_event.wait(8.0):
        result_queue.put("second retry timed out")
        return

    try:
        with ProjectLibraryLock(
            root,
            Path(root) / "projects",
            timeout=8.0,
        ):
            acquired_event.set()
            result_queue.put("second acquired after release")
    except Exception as error:
        result_queue.put("second retry error: {}".format(error))


class ProjectManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(
            prefix="project-manager-",
            dir=str(Path(__file__).resolve().parent),
        )
        self.root = Path(self.temp_dir.name)
        for relative in _PATH_CONFIG.values():
            (self.root / relative).mkdir(parents=True, exist_ok=True)
        (self.root / "config" / "schemas").mkdir(parents=True, exist_ok=True)
        (self.root / "projects" / "nouno_kids").mkdir(parents=True)
        (self.root / "projects" / "fatimah_cinema").mkdir(parents=True)
        for category in _ASSET_CATEGORIES:
            (self.root / "asset_library" / category).mkdir(
                parents=True,
                exist_ok=True,
            )

        self.path_manager = PathManager(_PATH_CONFIG, root=self.root)
        self.logger = logging.getLogger(
            "project-manager-test.{}".format(id(self))
        )
        self.logger.addHandler(logging.NullHandler())
        self.asset_logger = logging.getLogger(
            "project-manager-assets-test.{}".format(id(self))
        )
        self.asset_logger.addHandler(logging.NullHandler())
        self.asset_manager = AssetManager(
            path_manager=self.path_manager,
            logger=self.asset_logger,
        )
        self.manager = ProjectManager(
            path_manager=self.path_manager,
            asset_manager=self.asset_manager,
            logger=self.logger,
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_creates_project_schema_and_complete_layout(self) -> None:
        project = self.manager.create_project(
            "Pilot",
            "nouno_kids",
            description="First episode",
            production_settings={"frame_rate": 24},
        )
        project_dir = self.project_directory(project)

        self.assertEqual(project.name, "Pilot")
        self.assertEqual(project.production_settings, {"frame_rate": 24})
        self.assertEqual(
            json.loads((project_dir / "project.json").read_text(encoding="utf-8")),
            project.to_dict(),
        )
        for folder in (
            "scenes",
            "episodes",
            "shots",
            "assets",
            "local_overrides",
            "renders",
            "previews",
            "exports",
            "data",
            "logs",
        ):
            with self.subTest(folder=folder):
                self.assertTrue((project_dir / folder).is_dir())
        self.assertEqual(list((project_dir / "assets").iterdir()), [])

    def test_project_ids_are_unique_across_production_roots(self) -> None:
        project_id = str(uuid.uuid4())
        self.manager.create_project("Kids", "nouno_kids", project_id=project_id)

        with self.assertRaises(DuplicateProjectIdError):
            self.manager.create_project(
                "Cinema",
                "fatimah_cinema",
                project_id=project_id,
            )

    def test_process_lock_prevents_duplicate_project_creation(self) -> None:
        project_id = str(uuid.uuid4())
        context = multiprocessing.get_context("spawn")
        queue = context.Queue()
        processes = [
            context.Process(
                target=_create_project_process,
                args=(str(self.root), project_id, queue),
            )
            for _ in range(2)
        ]
        try:
            for process in processes:
                process.start()
            outcomes = [queue.get(timeout=45) for _ in processes]
            for process in processes:
                process.join(timeout=45)
                self.assertEqual(process.exitcode, 0)
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                    process.join()
            queue.close()

        self.assertCountEqual(outcomes, ["created", "duplicate"])
        self.assertEqual(
            len([p for p in self.manager.search_projects() if p.project_id == project_id]),
            1,
        )

    def test_process_lock_serializes_concurrent_settings_updates(self) -> None:
        project = self.manager.create_project("Concurrent", "fatimah_cinema")
        context = multiprocessing.get_context("spawn")
        queue = context.Queue()
        processes = [
            context.Process(
                target=_update_project_setting_process,
                args=(str(self.root), project.project_id, "camera", "A", queue),
            ),
            context.Process(
                target=_update_project_setting_process,
                args=(str(self.root), project.project_id, "lens", "50mm", queue),
            ),
        ]
        try:
            for process in processes:
                process.start()
            outcomes = [queue.get(timeout=45) for _ in processes]
            for process in processes:
                process.join(timeout=45)
                self.assertEqual(process.exitcode, 0)
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                    process.join()
            queue.close()

        self.assertEqual(outcomes, ["updated", "updated"])
        self.assertEqual(
            self.manager.get_project(project.project_id).production_settings,
            {"camera": "A", "lens": "50mm"},
        )

    @unittest.skipUnless(os.name == "nt", "Verifies the Windows msvcrt lock.")
    def test_windows_process_lock_blocks_until_holder_releases(self) -> None:
        context = multiprocessing.get_context("spawn")
        holder_acquired = context.Event()
        release_holder = context.Event()
        holder_released = context.Event()
        retry_second = context.Event()
        second_acquired = context.Event()
        result_queue = context.Queue()
        holder = context.Process(
            target=_hold_project_lock_process,
            args=(
                str(self.root),
                holder_acquired,
                release_holder,
                holder_released,
                result_queue,
            ),
        )
        contender = context.Process(
            target=_contend_for_project_lock_process,
            args=(
                str(self.root),
                holder_acquired,
                retry_second,
                second_acquired,
                result_queue,
            ),
        )
        try:
            holder.start()
            self.assertTrue(holder_acquired.wait(8.0))
            contender.start()

            self.assertEqual(result_queue.get(timeout=8.0), "second attempting")
            self.assertEqual(result_queue.get(timeout=8.0), "second blocked")
            self.assertTrue(holder.is_alive())
            self.assertFalse(holder_released.is_set())
            self.assertFalse(second_acquired.is_set())

            release_holder.set()
            self.assertTrue(holder_released.wait(8.0))
            retry_second.set()
            self.assertTrue(second_acquired.wait(8.0))
            self.assertEqual(
                result_queue.get(timeout=8.0),
                "second acquired after release",
            )

            holder.join(timeout=8.0)
            contender.join(timeout=8.0)
            self.assertEqual(holder.exitcode, 0)
            self.assertEqual(contender.exitcode, 0)
        finally:
            release_holder.set()
            retry_second.set()
            for process in (holder, contender):
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=3.0)
            result_queue.close()
            result_queue.join_thread()

    def test_search_and_settings_update(self) -> None:
        project = self.manager.create_project(
            "Moonlight feature",
            "fatimah_cinema",
            description="A drama project",
        )
        found = self.manager.search_projects(
            query="moonlight",
            production_type="fatimah_cinema",
            status="active",
        )
        updated = self.manager.update_production_settings(
            project.project_id,
            {"resolution": "4K"},
        )

        self.assertEqual([item.project_id for item in found], [project.project_id])
        self.assertEqual(updated.production_settings, {"resolution": "4K"})
        with self.assertRaises(ProjectValidationError):
            self.manager.update_production_settings(project.project_id, [])

    def test_atomic_manifest_failure_preserves_previous_project(self) -> None:
        project = self.manager.create_project("Stable", "nouno_kids")
        manifest_path = self.project_directory(project) / "project.json"
        original_bytes = manifest_path.read_bytes()

        with mock.patch(
            "engine.project_manager.repository.os.replace",
            side_effect=OSError("injected replace failure"),
        ):
            with self.assertRaises(ProjectStorageError):
                self.manager.update_production_settings(
                    project.project_id,
                    {"quality": "high"},
                )

        self.assertEqual(manifest_path.read_bytes(), original_bytes)
        self.assertEqual(
            list(self.project_directory(project).glob(".project-json-*.tmp")),
            [],
        )
        self.assertEqual(
            self.manager.get_project(project.project_id).production_settings,
            {},
        )

    def test_rejects_non_finite_values_and_duplicate_manifest_keys(self) -> None:
        project = self.manager.create_project("Strict JSON", "nouno_kids")
        manifest_path = self.project_directory(project) / "project.json"
        original_bytes = manifest_path.read_bytes()

        with self.assertRaises(ProjectValidationError):
            self.manager.update_production_settings(
                project.project_id,
                {"invalid": float("nan")},
            )
        self.assertEqual(manifest_path.read_bytes(), original_bytes)

        manifest_text = original_bytes.decode("utf-8")
        manifest_path.write_text(
            manifest_text.replace(
                '"production_settings": {}',
                '"production_settings": {"invalid": NaN}',
            ),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ProjectStorageError, "Non-standard JSON"):
            self.manager.get_project(project.project_id)

        manifest_path.write_text(
            manifest_text.replace(
                '"name": "Strict JSON",',
                '"name": "first",\n  "name": "Strict JSON",',
            ),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ProjectStorageError, "Duplicate JSON"):
            self.manager.get_project(project.project_id)

    def test_open_and_close_project_context(self) -> None:
        project = self.manager.create_project("Open and close", "fatimah_cinema")

        opened = self.manager.open_project(project.project_id)
        self.assertEqual(opened.project_id, project.project_id)
        self.assertEqual(self.manager.active_project_id, project.project_id)

        self.manager.close_project()
        self.assertIsNone(self.manager.active_project_id)

    def test_project_asset_override_open_close_archive_end_to_end(self) -> None:
        asset = self.register_asset("full-flow-asset", "1.0.0", b"asset payload")
        source_path = self.root / asset.file_path
        source_before = source_path.read_bytes()
        project = self.manager.create_project(
            "Full lifecycle",
            "nouno_kids",
            description="Project Manager integration flow",
        )
        linked = self.manager.add_asset_reference(
            project.project_id,
            asset.asset_id,
            asset.version,
        )
        override = self.manager.create_local_override(
            project.project_id,
            asset.asset_id,
            asset.version,
        )
        override_path = self.project_directory(project) / Path(override.file_path)

        opened = self.manager.open_project(project.project_id)
        self.assertEqual(opened.assets, linked.assets)
        self.assertEqual(opened.local_overrides, (override,))
        self.assertEqual(self.manager.active_project_id, project.project_id)

        self.manager.close_project()
        self.assertIsNone(self.manager.active_project_id)
        archived = self.manager.archive_project(project.project_id)
        manifest_path = self.project_directory(project) / "project.json"
        archived_manifest = manifest_path.read_bytes()

        self.assertEqual(archived.status, "archived")
        self.assertTrue(override_path.is_file())
        self.assertEqual(source_path.read_bytes(), source_before)
        with self.assertRaises(ProjectArchivedError):
            self.manager.update_production_settings(
                project.project_id,
                {"after_archive": True},
            )
        self.assertEqual(manifest_path.read_bytes(), archived_manifest)

    def test_asset_versions_remain_pinned_until_explicit_change(self) -> None:
        first = self.register_asset("pin-version", "1.0.0", b"v1")
        project = self.manager.create_project("Pinned", "nouno_kids")
        self.manager.add_asset_reference(
            project.project_id,
            first.asset_id,
            first.version,
        )
        self.asset_manager.register_version(
            first.asset_id,
            "1.1.0",
            self.create_source("pin-v2.bin", b"v2"),
        )

        pinned = self.manager.get_project(project.project_id)
        changed = self.manager.change_asset_version(
            project.project_id,
            first.asset_id,
            expected_version="1.0.0",
            new_version="1.1.0",
        )

        self.assertEqual(pinned.assets[0].version, "1.0.0")
        self.assertEqual(changed.assets[0].version, "1.1.0")
        with self.assertRaises(ProjectConflictError):
            self.manager.change_asset_version(
                project.project_id,
                first.asset_id,
                expected_version="1.0.0",
                new_version="1.1.0",
            )

    def test_creates_override_with_verified_hashes_without_changing_source(self) -> None:
        asset = self.register_asset("override-hash", "1.0.0", b"original asset")
        project = self.manager.create_project("Overrides", "nouno_kids")
        self.manager.add_asset_reference(project.project_id, asset.asset_id, asset.version)
        source_path = self.root / asset.file_path
        original_source = source_path.read_bytes()

        override = self.manager.create_local_override(
            project.project_id,
            asset.asset_id,
            asset.version,
        )
        project_dir = self.project_directory(project)
        override_path = project_dir / Path(override.file_path)

        self.assertEqual(override.source_sha256, hashlib.sha256(original_source).hexdigest())
        self.assertEqual(
            override.override_sha256,
            hashlib.sha256(override_path.read_bytes()).hexdigest(),
        )
        self.assertEqual(override_path.read_bytes(), original_source)
        self.assertEqual(source_path.read_bytes(), original_source)
        self.assertEqual(self.manager.validate_project(project.project_id), [])

    def test_detects_local_override_changes_and_accepts_explicit_edit(self) -> None:
        asset = self.register_asset("override-edit", "1.0.0", b"source")
        project = self.manager.create_project("Edit override", "nouno_kids")
        self.manager.add_asset_reference(project.project_id, asset.asset_id, asset.version)
        override = self.manager.create_local_override(
            project.project_id,
            asset.asset_id,
            asset.version,
        )
        local_path = self.project_directory(project) / Path(override.file_path)
        source_bytes = (self.root / asset.file_path).read_bytes()
        local_path.write_bytes(b"local edit")

        issues = self.manager.validate_project(project.project_id)
        accepted = self.manager.accept_local_override_edit(
            project.project_id,
            override.override_id,
        )

        self.assertTrue(any("SHA-256 mismatch" in issue for issue in issues))
        self.assertEqual(accepted.override_sha256, hashlib.sha256(b"local edit").hexdigest())
        self.assertEqual(self.manager.validate_project(project.project_id), [])
        self.assertEqual((self.root / asset.file_path).read_bytes(), source_bytes)

    def test_reports_missing_override_payload(self) -> None:
        asset = self.register_asset("missing-override", "1.0.0", b"source")
        project = self.manager.create_project("Missing override", "nouno_kids")
        self.manager.add_asset_reference(project.project_id, asset.asset_id, asset.version)
        override = self.manager.create_local_override(
            project.project_id,
            asset.asset_id,
            asset.version,
        )
        (self.project_directory(project) / Path(override.file_path)).unlink()

        issues = self.manager.validate_project(project.project_id)

        self.assertTrue(any("invalid" in issue.lower() for issue in issues))

    def test_rejects_source_changes_during_copy_and_preserves_source(self) -> None:
        asset = self.register_asset("moving-source", "1.0.0", b"stable source")
        project = self.manager.create_project("Changing source", "nouno_kids")
        self.manager.add_asset_reference(project.project_id, asset.asset_id, asset.version)
        source_path = self.root / asset.file_path
        source_before = source_path.read_bytes()
        real_hash = self.manager.repository.sha256_file
        source_hash_calls = [0]

        def altered_source_hash(path: Path, allowed_root: Path):
            if path == source_path:
                source_hash_calls[0] += 1
                if source_hash_calls[0] == 1:
                    path.write_bytes(b"concurrent source mutation")
                    try:
                        return real_hash(path, allowed_root)
                    finally:
                        path.write_bytes(source_before)
            return real_hash(path, allowed_root)

        with mock.patch.object(
            self.manager.repository,
            "sha256_file",
            side_effect=altered_source_hash,
        ):
            with self.assertRaises(ProjectStorageError):
                self.manager.create_local_override(
                    project.project_id,
                    asset.asset_id,
                    asset.version,
                )

        self.assertEqual(source_path.read_bytes(), source_before)
        self.assertEqual(
            self.manager.get_project(project.project_id).local_overrides,
            (),
        )
        self.assertEqual(
            list((self.project_directory(project) / "local_overrides").iterdir()),
            [],
        )

    def test_failed_partial_copy_cleans_only_owned_staging(self) -> None:
        asset = self.register_asset("partial-copy", "1.0.0", b"original")
        project = self.manager.create_project("Copy failure", "nouno_kids")
        self.manager.add_asset_reference(project.project_id, asset.asset_id, asset.version)
        overrides_root = self.project_directory(project) / "local_overrides"
        unrelated = overrides_root / "keep-me.txt"
        unrelated.write_bytes(b"not owned by the operation")
        source_path = self.root / asset.file_path
        source_before = source_path.read_bytes()

        def write_partial_then_fail(
            source: Path,
            source_root: Path,
            destination: Path,
            destination_root: Path,
            expected_info,
        ):
            destination.write_bytes(b"partial data")
            raise ProjectStorageError("injected copy failure")

        with mock.patch.object(
            self.manager.repository,
            "copy_and_verify_source",
            side_effect=write_partial_then_fail,
        ):
            with self.assertRaises(ProjectStorageError):
                self.manager.create_local_override(
                    project.project_id,
                    asset.asset_id,
                    asset.version,
                )

        self.assertEqual(unrelated.read_bytes(), b"not owned by the operation")
        self.assertEqual(source_path.read_bytes(), source_before)
        self.assertEqual(list(overrides_root.iterdir()), [unrelated])
        self.assertEqual(
            self.manager.get_project(project.project_id).local_overrides,
            (),
        )

    def test_manifest_failure_after_override_publish_rolls_back_override_only(self) -> None:
        asset = self.register_asset("manifest-override-failure", "1.0.0", b"source")
        project = self.manager.create_project("Manifest failure", "nouno_kids")
        self.manager.add_asset_reference(project.project_id, asset.asset_id, asset.version)
        overrides_root = self.project_directory(project) / "local_overrides"
        unrelated = overrides_root / "keep-me.txt"
        unrelated.write_bytes(b"preserve")
        source_path = self.root / asset.file_path
        source_before = source_path.read_bytes()

        with mock.patch.object(
            self.manager.repository,
            "write_manifest_atomic",
            side_effect=ProjectStorageError("injected manifest failure"),
        ):
            with self.assertRaises(ProjectStorageError):
                self.manager.create_local_override(
                    project.project_id,
                    asset.asset_id,
                    asset.version,
                )

        self.assertEqual(source_path.read_bytes(), source_before)
        self.assertEqual(unrelated.read_bytes(), b"preserve")
        self.assertEqual(list(overrides_root.iterdir()), [unrelated])
        self.assertEqual(
            self.manager.get_project(project.project_id).local_overrides,
            (),
        )

    def test_override_collision_never_replaces_existing_directory(self) -> None:
        asset = self.register_asset("override-collision", "1.0.0", b"source")
        project = self.manager.create_project("Collision", "nouno_kids")
        self.manager.add_asset_reference(project.project_id, asset.asset_id, asset.version)
        override_id = str(uuid.uuid4())
        collision_dir = (
            self.project_directory(project) / "local_overrides" / override_id
        )
        collision_dir.mkdir()
        existing_file = collision_dir / "preserve.bin"
        existing_file.write_bytes(b"existing")

        with self.assertRaises(ProjectConflictError):
            self.manager.create_local_override(
                project.project_id,
                asset.asset_id,
                asset.version,
                override_id=override_id,
            )

        self.assertEqual(existing_file.read_bytes(), b"existing")
        self.assertEqual(
            self.manager.get_project(project.project_id).local_overrides,
            (),
        )

    def test_rejects_reparse_source_path(self) -> None:
        asset = self.register_asset("reparse-override", "1.0.0", b"source")
        project = self.manager.create_project("Reparse", "nouno_kids")
        self.manager.add_asset_reference(project.project_id, asset.asset_id, asset.version)
        source_path = (self.root / asset.file_path).resolve()
        from engine.core import path_manager as path_manager_module

        real_check = path_manager_module._is_reparse_point

        def reject_source(path: Path) -> bool:
            if path == source_path:
                return True
            return real_check(path)

        with mock.patch.object(
            path_manager_module,
            "_is_reparse_point",
            side_effect=reject_source,
        ):
            with self.assertRaisesRegex(ProjectAssetError, "reparse point"):
                self.manager.create_local_override(
                    project.project_id,
                    asset.asset_id,
                    asset.version,
                )

        self.assertEqual(
            self.manager.get_project(project.project_id).local_overrides,
            (),
        )

    def test_rejects_path_manager_root_outside_studio(self) -> None:
        outside_root = Path(self.root.anchor) / "not-the-studio"

        with self.assertRaises(PathValidationError):
            PathManager(_PATH_CONFIG, root=outside_root)

    def test_rejects_path_traversal_and_invalid_override_filenames(self) -> None:
        for filename in (
            "../escape.bin",
            "folder\\escape.bin",
            ".",
            "..",
            "CON.txt",
            "CON .txt",
            "CONIN$.txt",
            "COM¹.bin",
            "bad?.bin",
        ):
            with self.subTest(filename=filename):
                with self.assertRaises(ProjectValidationError):
                    self.manager.validator.validate_original_filename(filename)

        with self.assertRaises(ProjectStorageError):
            self.manager.repository.safe_path(
                self.root / ".." / "outside",
                self.root / "projects",
            )

    def test_archived_projects_reject_all_manager_mutations(self) -> None:
        asset = self.register_asset("archived-asset", "1.0.0", b"source")
        project = self.manager.create_project("Archived", "nouno_kids")
        self.manager.add_asset_reference(project.project_id, asset.asset_id, asset.version)
        override = self.manager.create_local_override(
            project.project_id,
            asset.asset_id,
            asset.version,
        )
        archived = self.manager.archive_project(project.project_id)
        self.assertEqual(archived.status, "archived")

        operations = (
            lambda: self.manager.update_production_settings(
                project.project_id, {"new": True}
            ),
            lambda: self.manager.add_asset_reference(
                project.project_id, asset.asset_id + "-other", asset.version
            ),
            lambda: self.manager.change_asset_version(
                project.project_id, asset.asset_id, asset.version, "1.0.1"
            ),
            lambda: self.manager.create_local_override(
                project.project_id, asset.asset_id, asset.version
            ),
            lambda: self.manager.accept_local_override_edit(
                project.project_id, override.override_id
            ),
            lambda: self.manager.archive_project(project.project_id),
        )
        for operation in operations:
            with self.subTest(operation=operation):
                with self.assertRaises(ProjectArchivedError):
                    operation()

        self.assertEqual(
            self.manager.get_project(project.project_id).status,
            "archived",
        )

    def test_schema_enforces_types_required_enum_patterns_and_datetime(self) -> None:
        valid = self.manager.create_project("Schema", "nouno_kids").to_dict()
        invalid_records = []

        missing_required = dict(valid)
        missing_required.pop("project_id")
        invalid_records.append(missing_required)

        extra_property = dict(valid)
        extra_property["unexpected"] = True
        invalid_records.append(extra_property)

        invalid_type = dict(valid)
        invalid_type["name"] = 42
        invalid_records.append(invalid_type)

        invalid_min_length = dict(valid)
        invalid_min_length["name"] = ""
        invalid_records.append(invalid_min_length)

        invalid_enum = dict(valid)
        invalid_enum["production_type"] = "other"
        invalid_records.append(invalid_enum)

        invalid_pattern = dict(valid)
        invalid_pattern["project_version"] = "01.0.0"
        invalid_records.append(invalid_pattern)

        invalid_date = dict(valid)
        invalid_date["created_at"] = "2024-01-02 12:00:00Z"
        invalid_records.append(invalid_date)

        invalid_items = dict(valid)
        invalid_items["assets"] = [{}]
        invalid_records.append(invalid_items)

        for data in invalid_records:
            with self.subTest(data=data):
                with self.assertRaises(ProjectValidationError):
                    self.manager.validator.validate(data)

    def test_schema_rejects_unsupported_keywords_and_bad_required_definitions(self) -> None:
        schema_path = (
            Path(__file__).resolve().parents[2]
            / "config"
            / "schemas"
            / "project.schema.json"
        )
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        schema["minItems"] = 1
        unsupported_path = self.root / "config" / "schemas" / "unsupported.json"
        unsupported_path.write_text(json.dumps(schema), encoding="utf-8")

        with self.assertRaisesRegex(ProjectValidationError, "Unsupported"):
            ProjectValidator(unsupported_path)

        schema.pop("minItems")
        schema["required"].append("missing_property")
        invalid_required_path = (
            self.root / "config" / "schemas" / "invalid-required.json"
        )
        invalid_required_path.write_text(json.dumps(schema), encoding="utf-8")
        with self.assertRaisesRegex(ProjectValidationError, "declared in properties"):
            ProjectValidator(invalid_required_path)

    def test_reports_missing_asset_when_pinned_version_is_unavailable(self) -> None:
        project = self.manager.create_project("Missing asset", "nouno_kids")
        with self.assertRaises(ProjectAssetError):
            self.manager.add_asset_reference(
                project.project_id,
                "not-registered",
                "1.0.0",
            )

    def register_asset(
        self,
        asset_id: str,
        version: str,
        content: bytes,
        filename: str = "payload.bin",
    ) -> Asset:
        return self.asset_manager.register_asset(
            {
                "asset_id": asset_id,
                "name": "Asset {}".format(asset_id),
                "category": "characters",
                "description": "Project Manager unit-test asset.",
                "version": version,
                "metadata": {},
            },
            self.create_source(filename, content),
        )

    def create_source(self, filename: str, content: bytes) -> Path:
        source_dir = self.root / "incoming"
        source_dir.mkdir(exist_ok=True)
        source_path = source_dir / filename
        source_path.write_bytes(content)
        return source_path

    def project_directory(self, project) -> Path:
        return (
            self.root
            / "projects"
            / project.production_type
            / project.project_id
        )


if __name__ == "__main__":
    unittest.main()
