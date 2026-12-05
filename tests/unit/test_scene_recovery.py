"""Recovery, serialization, and cross-process Scene Manager tests."""

import base64
import errno
import hashlib
import json
import logging
import multiprocessing
import os
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from queue import Empty
from unittest import mock

from engine.asset_manager import AssetManager
from engine.core.path_manager import PathManager
from engine.project_manager import ProjectArchivedError, ProjectManager
from engine.scene_manager import (
    SceneConflictError,
    SceneIntegrityError,
    SceneJournalConflictError,
    SceneJournalNotPublishedError,
    SceneManager,
    ScenePublicationUnknownError,
    SceneRecoveryPendingError,
    SceneStorageError,
    SceneTransactionConflictError,
)
from engine.scene_manager.transactions import (
    SERIALIZATION_PROFILE,
    SerializationProfileError,
    canonical_json_bytes,
    strict_json_loads,
)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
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


def _independent_canonical_json_bytes(value) -> bytes:
    text = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return (text + "\n").encode("utf-8", errors="strict")


def _independent_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _scene_manager_for_root(root: str) -> SceneManager:
    project_root = Path(root)
    path_manager = PathManager(_PATH_CONFIG, root=project_root)
    logger = logging.getLogger("scene-recovery-process")
    logger.addHandler(logging.NullHandler())
    asset_logger = logging.getLogger("scene-recovery-process-assets")
    asset_logger.addHandler(logging.NullHandler())
    asset_manager = AssetManager(path_manager=path_manager, logger=asset_logger)
    project_manager = ProjectManager(
        path_manager=path_manager,
        asset_manager=asset_manager,
        logger=logger,
    )
    return SceneManager(project_manager=project_manager, logger=logger)


def _crash_after_create_journal(
    root: str,
    project_id: str,
    scene_id: str,
) -> None:
    manager = _scene_manager_for_root(root)
    publish = manager.repository.publish_transaction_record

    def publish_then_crash(*args, **kwargs):
        publish(*args, **kwargs)
        os._exit(71)

    manager.repository.publish_transaction_record = publish_then_crash
    manager.create_scene(
        project_id,
        "Crash-created scene",
        scene_id=scene_id,
    )


def _crash_during_scene_update(
    root: str,
    project_id: str,
    scene_id: str,
    expected_version: str,
    crash_point: str,
    updated_name: str,
) -> None:
    manager = _scene_manager_for_root(root)
    repository = manager.repository
    if crash_point == "journal":
        publish = repository.publish_transaction_record

        def publish_then_crash(*args, **kwargs):
            publish(*args, **kwargs)
            os._exit(72)

        repository.publish_transaction_record = publish_then_crash
    elif crash_point == "snapshot":
        write_new = repository.write_new_bytes

        def write_snapshot_then_crash(path, allowed_root, data):
            result = write_new(path, allowed_root, data)
            if Path(path).parent.name == "versions":
                os._exit(73)
            return result

        repository.write_new_bytes = write_snapshot_then_crash
    elif crash_point in ("manifest", "index"):
        replace = repository.replace_bytes_if_hash
        target_name = "scene.json" if crash_point == "manifest" else "scene_index.json"
        exit_code = 74 if crash_point == "manifest" else 75

        def replace_then_maybe_crash(path, allowed_root, data, expected_hash):
            result = replace(path, allowed_root, data, expected_hash)
            if Path(path).name == target_name:
                os._exit(exit_code)
            return result

        repository.replace_bytes_if_hash = replace_then_maybe_crash
    else:
        raise ValueError("Unknown crash point: {}".format(crash_point))

    manager.update_scene(
        project_id,
        scene_id,
        {"name": updated_name},
        expected_version=expected_version,
    )


def _crash_after_reorder_journal(
    root: str,
    project_id: str,
    scene_ids,
) -> None:
    manager = _scene_manager_for_root(root)
    publish = manager.repository.publish_transaction_record

    def publish_then_crash(*args, **kwargs):
        publish(*args, **kwargs)
        os._exit(76)

    manager.repository.publish_transaction_record = publish_then_crash
    manager.reorder_scenes(project_id, scene_ids)


def _first_contended_scene_update(
    root: str,
    project_id: str,
    scene_id: str,
    expected_version: str,
    entered_event,
    release_event,
    result_queue,
) -> None:
    manager = _scene_manager_for_root(root)
    publish = manager.repository.publish_transaction_record

    def pause_inside_locked_update(*args, **kwargs):
        entered_event.set()
        if not release_event.wait(12.0):
            raise TimeoutError("Timed out waiting to release first scene update.")
        return publish(*args, **kwargs)

    manager.repository.publish_transaction_record = pause_inside_locked_update
    try:
        manager.update_scene(
            project_id,
            scene_id,
            {"name": "First process"},
            expected_version=expected_version,
        )
    except Exception as error:
        result_queue.put("first-error: {}".format(error))
    else:
        result_queue.put("first-updated")


def _second_contended_scene_update(
    root: str,
    project_id: str,
    scene_id: str,
    expected_version: str,
    result_queue,
) -> None:
    result_queue.put("second-attempting")
    manager = _scene_manager_for_root(root)
    try:
        manager.update_scene(
            project_id,
            scene_id,
            {"description": "Second process"},
            expected_version=expected_version,
        )
    except SceneConflictError:
        result_queue.put("second-conflict")
    except Exception as error:
        result_queue.put("second-error: {}".format(error))
    else:
        result_queue.put("second-updated")


class SceneRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="scene-recovery-test-",
            dir=str(_PROJECT_ROOT / "tests"),
        )
        self.root = Path(self.temporary_directory.name)
        for folder in _PATH_CONFIG.values():
            (self.root / folder).mkdir()
        (self.root / "projects" / "nouno_kids").mkdir()
        (self.root / "projects" / "fatimah_cinema").mkdir()
        for category in _ASSET_CATEGORIES:
            (self.root / "asset_library" / category).mkdir()

        self.manager = _scene_manager_for_root(str(self.root))
        self.project = self.manager.project_manager.create_project(
            "Recovery test",
            "nouno_kids",
        )
        self.project_directory = self.manager.project_manager.repository.project_directory(
            self.project.project_id,
            self.project.production_type,
        )

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def _run_crash_process(self, target, args) -> int:
        context = multiprocessing.get_context("spawn")
        process = context.Process(target=target, args=args)
        process.start()
        process.join(20.0)
        if process.is_alive():
            process.terminate()
            process.join(5.0)
            self.fail("Crash simulation process did not reach its failpoint.")
        return process.exitcode

    def _leave_update_journal(self, scene, crash_point: str = "journal"):
        exit_codes = {
            "journal": 72,
            "snapshot": 73,
            "manifest": 74,
            "index": 75,
        }
        exit_code = self._run_crash_process(
            _crash_during_scene_update,
            (
                str(self.root),
                self.project.project_id,
                scene.scene_id,
                scene.version,
                crash_point,
                "Committed target",
            ),
        )
        self.assertEqual(exit_code, exit_codes[crash_point])
        transaction_directory = (
            self.project_directory / "scenes" / ".transactions"
        )
        return next(transaction_directory.glob("*.json"))

    def _capture_project_tree(self):
        directories = set()
        files = {}
        for path in self.root.rglob("*"):
            relative_path = str(path.relative_to(self.root))
            if path.is_dir():
                directories.add(relative_path)
            elif path.is_file():
                files[relative_path] = path.read_bytes()
        return {"directories": directories, "files": files}

    def _assert_recovery_tree_unchanged(self, before, scene):
        after = self._capture_project_tree()
        self.assertEqual(after, before)
        manifest_relative_path = str(
            (
                self.project_directory
                / "scenes"
                / scene.scene_id
                / "scene.json"
            ).relative_to(self.root)
        )
        before_scene = strict_json_loads(before["files"][manifest_relative_path])
        after_scene = strict_json_loads(after["files"][manifest_relative_path])
        self.assertEqual(after_scene["version"], before_scene["version"])
        return after

    def _assert_journal_lstat_error_is_unknown(self, injected_error) -> None:
        scene = self.manager.create_scene(
            self.project.project_id,
            "Journal lstat error",
        )
        before = self._capture_project_tree()
        repository = self.manager.repository
        original_publish = repository.publish_transaction_record
        original_lstat = Path.lstat
        state = {}
        transaction_directory = (
            self.project_directory / "scenes" / ".transactions"
        )

        def publish_then_arm_lstat(project_directory, transaction_id, data):
            state["transaction_id"] = transaction_id
            state["journal_bytes"] = data
            original_publish(project_directory, transaction_id, data)
            state["armed"] = True

        def fail_final_journal_lstat(path, *args, **kwargs):
            if (
                state.get("armed")
                and path == transaction_directory
                / "{}.json".format(state["transaction_id"])
            ):
                raise injected_error
            return original_lstat(path, *args, **kwargs)

        with mock.patch.object(
            repository,
            "publish_transaction_record",
            side_effect=publish_then_arm_lstat,
        ), mock.patch.object(
            Path,
            "lstat",
            new=fail_final_journal_lstat,
        ):
            with self.assertRaises(ScenePublicationUnknownError):
                self.manager.update_scene(
                    self.project.project_id,
                    scene.scene_id,
                    {"name": "Must remain unapplied"},
                    expected_version=scene.version,
                )

        after = self._capture_project_tree()
        journal_path = transaction_directory / "{}.json".format(
            state["transaction_id"]
        )
        journal_relative_path = str(
            journal_path.relative_to(self.root)
        )
        self.assertEqual(after["directories"], before["directories"])
        self.assertEqual(set(after["files"]) - set(before["files"]), {
            journal_relative_path,
        })
        self.assertEqual(set(before["files"]) - set(after["files"]), set())
        for relative_path, original_bytes in before["files"].items():
            self.assertEqual(after["files"][relative_path], original_bytes)
        self.assertEqual(
            after["files"][journal_relative_path],
            state["journal_bytes"],
        )
        manifest_relative_path = str(
            (
                self.project_directory
                / "scenes"
                / scene.scene_id
                / "scene.json"
            ).relative_to(self.root)
        )
        original_scene = strict_json_loads(before["files"][manifest_relative_path])
        unchanged_scene = strict_json_loads(after["files"][manifest_relative_path])
        self.assertEqual(unchanged_scene["version"], original_scene["version"])
        self.assertEqual(
            {
                path: data
                for path, data in before["files"].items()
                if "versions" in Path(path).parts
            },
            {
                path: data
                for path, data in after["files"].items()
                if "versions" in Path(path).parts
            },
        )

    def _assert_recovery_scandir_error_is_unknown(self, injected_error) -> None:
        scene = self.manager.create_scene(
            self.project.project_id,
            "Recovery scandir error",
        )
        journal_path = self._leave_update_journal(scene)
        before = self._capture_project_tree()
        transaction_directory = (
            self.project_directory / "scenes" / ".transactions"
        )
        original_scandir = os.scandir

        def fail_transaction_scandir(path):
            if Path(path) == transaction_directory:
                raise injected_error
            return original_scandir(path)

        with mock.patch(
            "engine.scene_manager.transactions.os.scandir",
            new=fail_transaction_scandir,
        ):
            with self.assertRaises(ScenePublicationUnknownError):
                self.manager.recover_project(self.project.project_id)

        after = self._capture_project_tree()
        self.assertEqual(after, before)
        self.assertEqual(
            journal_path.read_bytes(),
            before["files"][
                str(journal_path.relative_to(self.root))
            ],
        )

    def _assert_file_not_found_during_preflight_is_unknown(
        self,
        during_recovery: bool,
    ) -> None:
        scene = self.manager.create_scene(
            self.project.project_id,
            "Preflight FileNotFoundError",
        )
        repository = self.manager.repository
        transaction_directory = (
            self.project_directory / "scenes" / ".transactions"
        )
        scenes_directory = self.project_directory / "scenes"
        state = {
            "armed": during_recovery,
            "matching_calls": 0,
        }
        original_safe_path = repository.safe_path

        if during_recovery:
            journal_path = self._leave_update_journal(scene)
            before = self._capture_project_tree()
        else:
            original_publish = repository.publish_transaction_record

            def publish_then_arm_preflight(project_directory, transaction_id, data):
                state["transaction_id"] = transaction_id
                state["journal_bytes"] = data
                original_publish(project_directory, transaction_id, data)
                state["armed"] = True
                raise OSError("injected error after final journal publication")

            journal_path = None
            before = self._capture_project_tree()

        def fail_preflight(path, allowed_root):
            if (
                state["armed"]
                and Path(path) == transaction_directory
                and Path(allowed_root) == scenes_directory
            ):
                state["matching_calls"] += 1
                expected_call = 2 if during_recovery else 1
                if state["matching_calls"] == expected_call:
                    raise FileNotFoundError("injected preflight failure")
            return original_safe_path(path, allowed_root)

        with mock.patch.object(
            repository,
            "safe_path",
            side_effect=fail_preflight,
        ):
            if during_recovery:
                with self.assertRaises(ScenePublicationUnknownError):
                    self.manager.recover_project(self.project.project_id)
            else:
                with mock.patch.object(
                    repository,
                    "publish_transaction_record",
                    side_effect=publish_then_arm_preflight,
                ):
                    with self.assertRaises(ScenePublicationUnknownError):
                        self.manager.update_scene(
                            self.project.project_id,
                            scene.scene_id,
                            {"name": "Must remain unapplied"},
                            expected_version=scene.version,
                        )

        after = self._capture_project_tree()
        if during_recovery:
            self.assertEqual(after, before)
            self.assertEqual(journal_path.read_bytes(), before["files"][
                str(journal_path.relative_to(self.root))
            ])
        else:
            journal_path = transaction_directory / "{}.json".format(
                state["transaction_id"]
            )
            journal_relative_path = str(
                journal_path.relative_to(self.root)
            )
            self.assertEqual(after["directories"], before["directories"])
            self.assertEqual(
                set(after["files"]) - set(before["files"]),
                {journal_relative_path},
            )
            self.assertEqual(set(before["files"]) - set(after["files"]), set())
            for relative_path, original_bytes in before["files"].items():
                self.assertEqual(after["files"][relative_path], original_bytes)
            self.assertEqual(
                after["files"][journal_relative_path],
                state["journal_bytes"],
            )
            manifest_relative_path = str(
                (
                    self.project_directory
                    / "scenes"
                    / scene.scene_id
                    / "scene.json"
                ).relative_to(self.root)
            )
            self.assertEqual(
                strict_json_loads(after["files"][manifest_relative_path])["version"],
                scene.version,
            )

    def test_journal_lstat_permission_error_is_unknown_and_preserves_evidence(
        self,
    ) -> None:
        self._assert_journal_lstat_error_is_unknown(
            PermissionError("injected journal lstat sharing violation")
        )

    def test_journal_lstat_io_error_is_unknown_and_preserves_evidence(self) -> None:
        self._assert_journal_lstat_error_is_unknown(
            OSError(errno.EIO, "injected journal lstat I/O error")
        )

    def test_recovery_scandir_permission_error_is_unknown_and_preserves_evidence(
        self,
    ) -> None:
        self._assert_recovery_scandir_error_is_unknown(
            PermissionError("injected transaction enumeration denial")
        )

    def test_recovery_scandir_io_error_is_unknown_and_preserves_evidence(
        self,
    ) -> None:
        self._assert_recovery_scandir_error_is_unknown(
            OSError(errno.EIO, "injected transaction enumeration I/O error")
        )

    def test_journal_preflight_file_not_found_is_unknown(self) -> None:
        self._assert_file_not_found_during_preflight_is_unknown(
            during_recovery=False,
        )

    def test_recovery_preflight_file_not_found_is_unknown(self) -> None:
        self._assert_file_not_found_during_preflight_is_unknown(
            during_recovery=True,
        )

    def test_recovery_handles_project_without_transactions_directory(self) -> None:
        transaction_directory = (
            self.project_directory / "scenes" / ".transactions"
        )
        self.assertFalse(transaction_directory.exists())
        before = self._capture_project_tree()

        self.assertIsNone(self.manager.recover_project(self.project.project_id))

        self.assertFalse(transaction_directory.exists())
        self.assertEqual(self._capture_project_tree(), before)

    def test_journal_missing_with_stable_transactions_parent_is_unpublished(
        self,
    ) -> None:
        scene = self.manager.create_scene(
            self.project.project_id,
            "Verified missing journal",
        )
        before = self._capture_project_tree()
        transaction_directory = (
            self.project_directory / "scenes" / ".transactions"
        )
        repository = self.manager.repository
        state = {}
        original_lstat = Path.lstat

        def fail_before_publication(project_directory, transaction_id, data):
            state["transaction_id"] = transaction_id
            raise OSError("injected failure before journal publication")

        def report_final_journal_missing(path, *args, **kwargs):
            final_path = transaction_directory / "{}.json".format(
                state.get("transaction_id")
            )
            if state.get("transaction_id") and path == final_path:
                raise FileNotFoundError("injected missing final journal")
            return original_lstat(path, *args, **kwargs)

        with mock.patch.object(
            repository,
            "publish_transaction_record",
            side_effect=fail_before_publication,
        ), mock.patch.object(
            Path,
            "lstat",
            new=report_final_journal_missing,
        ):
            with self.assertRaises(SceneJournalNotPublishedError):
                self.manager.update_scene(
                    self.project.project_id,
                    scene.scene_id,
                    {"name": "Must remain unapplied"},
                    expected_version=scene.version,
                )

        self.assertEqual(self._capture_project_tree(), before)

    def test_recovery_parent_identity_change_is_unknown_and_preserves_state(
        self,
    ) -> None:
        scene = self.manager.create_scene(
            self.project.project_id,
            "Parent identity change",
        )
        journal_path = self._leave_update_journal(scene)
        before = self._capture_project_tree()
        scenes_directory = self.project_directory / "scenes"
        original_lstat = Path.lstat
        original_scandir = os.scandir
        state = {"armed": False}

        def arm_after_enumeration(path):
            result = original_scandir(path)
            state["armed"] = True
            return result

        def change_scenes_identity(path, *args, **kwargs):
            if state["armed"] and path == scenes_directory:
                actual = original_lstat(path, *args, **kwargs)
                changed = mock.Mock()
                changed.st_mode = actual.st_mode
                changed.st_dev = actual.st_dev
                changed.st_ino = actual.st_ino + 1
                return changed
            return original_lstat(path, *args, **kwargs)

        with mock.patch(
            "engine.scene_manager.transactions.os.scandir",
            new=arm_after_enumeration,
        ), mock.patch.object(
            Path,
            "lstat",
            new=change_scenes_identity,
        ):
            with self.assertRaises(ScenePublicationUnknownError):
                self.manager.recover_project(self.project.project_id)

        self._assert_recovery_tree_unchanged(before, scene)
        self.assertTrue(journal_path.exists())

    def test_recovery_parent_identity_unavailable_is_unknown_and_preserves_state(
        self,
    ) -> None:
        scene = self.manager.create_scene(
            self.project.project_id,
            "Parent identity unavailable",
        )
        journal_path = self._leave_update_journal(scene)
        before = self._capture_project_tree()
        scenes_directory = self.project_directory / "scenes"
        original_lstat = Path.lstat
        original_scandir = os.scandir
        state = {"armed": False}

        def arm_after_enumeration(path):
            result = original_scandir(path)
            state["armed"] = True
            return result

        def hide_scenes_inode(path, *args, **kwargs):
            if state["armed"] and path == scenes_directory:
                actual = original_lstat(path, *args, **kwargs)
                unavailable = mock.Mock()
                unavailable.st_mode = actual.st_mode
                unavailable.st_dev = actual.st_dev
                unavailable.st_ino = 0
                return unavailable
            return original_lstat(path, *args, **kwargs)

        with mock.patch(
            "engine.scene_manager.transactions.os.scandir",
            new=arm_after_enumeration,
        ), mock.patch.object(
            Path,
            "lstat",
            new=hide_scenes_inode,
        ):
            with self.assertRaises(ScenePublicationUnknownError):
                self.manager.recover_project(self.project.project_id)

        self._assert_recovery_tree_unchanged(before, scene)
        self.assertTrue(journal_path.exists())

    def test_recovery_missing_scenes_parent_is_unknown_and_preserves_state(
        self,
    ) -> None:
        scene = self.manager.create_scene(
            self.project.project_id,
            "Missing scenes parent",
        )
        before = self._capture_project_tree()
        scenes_directory = self.project_directory / "scenes"
        original_lstat = Path.lstat

        def report_scenes_parent_missing(path, *args, **kwargs):
            if path == scenes_directory:
                raise FileNotFoundError("injected missing scenes parent")
            return original_lstat(path, *args, **kwargs)

        with mock.patch.object(
            Path,
            "lstat",
            new=report_scenes_parent_missing,
        ):
            with self.assertRaises(ScenePublicationUnknownError):
                self.manager.recover_project(self.project.project_id)

        self._assert_recovery_tree_unchanged(before, scene)

    def test_journal_parent_identity_unavailable_after_publish_is_unknown(
        self,
    ) -> None:
        scene = self.manager.create_scene(
            self.project.project_id,
            "Unverifiable transaction parent",
        )
        before = self._capture_project_tree()
        repository = self.manager.repository
        transaction_directory = (
            self.project_directory / "scenes" / ".transactions"
        )
        original_publish = repository.publish_transaction_record
        original_lstat = Path.lstat
        state = {"armed": False}

        def publish_then_arm(project_directory, transaction_id, data):
            result = original_publish(project_directory, transaction_id, data)
            state["transaction_id"] = transaction_id
            state["journal_bytes"] = data
            state["armed"] = True
            return result

        def hide_transaction_inode(path, *args, **kwargs):
            if state["armed"] and path == transaction_directory:
                actual = original_lstat(path, *args, **kwargs)
                unavailable = mock.Mock()
                unavailable.st_mode = actual.st_mode
                unavailable.st_dev = actual.st_dev
                unavailable.st_ino = 0
                return unavailable
            return original_lstat(path, *args, **kwargs)

        with mock.patch.object(
            repository,
            "publish_transaction_record",
            side_effect=publish_then_arm,
        ), mock.patch.object(
            Path,
            "lstat",
            new=hide_transaction_inode,
        ):
            with self.assertRaises(ScenePublicationUnknownError):
                self.manager.update_scene(
                    self.project.project_id,
                    scene.scene_id,
                    {"name": "Must not apply while parent identity is unknown"},
                    expected_version=scene.version,
                )

        after = self._capture_project_tree()
        journal_path = transaction_directory / "{}.json".format(
            state["transaction_id"]
        )
        journal_relative_path = str(journal_path.relative_to(self.root))
        self.assertEqual(after["directories"], before["directories"])
        self.assertEqual(
            set(after["files"]) - set(before["files"]),
            {journal_relative_path},
        )
        self.assertEqual(set(before["files"]) - set(after["files"]), set())
        for relative_path, original_bytes in before["files"].items():
            self.assertEqual(after["files"][relative_path], original_bytes)
        self.assertEqual(
            after["files"][journal_relative_path],
            state["journal_bytes"],
        )
        manifest_relative_path = str(
            (
                self.project_directory
                / "scenes"
                / scene.scene_id
                / "scene.json"
            ).relative_to(self.root)
        )
        self.assertEqual(
            strict_json_loads(after["files"][manifest_relative_path])["version"],
            scene.version,
        )

    def test_recovery_transactions_parent_disappears_after_enumeration_is_unknown(
        self,
    ) -> None:
        scene = self.manager.create_scene(
            self.project.project_id,
            "Transactions parent disappears",
        )
        journal_path = self._leave_update_journal(scene)
        before = self._capture_project_tree()
        transaction_directory = (
            self.project_directory / "scenes" / ".transactions"
        )
        original_lstat = Path.lstat
        original_scandir = os.scandir
        state = {"armed": False}

        def arm_after_enumeration(path):
            result = original_scandir(path)
            if Path(path) == transaction_directory:
                state["armed"] = True
            return result

        def report_transaction_parent_missing(path, *args, **kwargs):
            if state["armed"] and Path(path) == transaction_directory:
                raise FileNotFoundError("injected missing transaction parent")
            return original_lstat(path, *args, **kwargs)

        with mock.patch(
            "engine.scene_manager.transactions.os.scandir",
            new=arm_after_enumeration,
        ), mock.patch.object(
            Path,
            "lstat",
            new=report_transaction_parent_missing,
        ):
            with self.assertRaises(ScenePublicationUnknownError):
                self.manager.recover_project(self.project.project_id)

        self._assert_recovery_tree_unchanged(before, scene)
        self.assertTrue(journal_path.exists())

    def test_recovery_journal_disappears_after_enumeration_is_unknown(
        self,
    ) -> None:
        scene = self.manager.create_scene(
            self.project.project_id,
            "Journal disappears after enumeration",
        )
        journal_path = self._leave_update_journal(scene)
        before = self._capture_project_tree()
        original_lstat = Path.lstat
        original_scandir = os.scandir
        state = {"armed": False}

        def arm_after_enumeration(path):
            result = original_scandir(path)
            state["armed"] = True
            return result

        def report_journal_missing(path, *args, **kwargs):
            if state["armed"] and path == journal_path:
                raise FileNotFoundError("injected missing enumerated journal")
            return original_lstat(path, *args, **kwargs)

        with mock.patch(
            "engine.scene_manager.transactions.os.scandir",
            new=arm_after_enumeration,
        ), mock.patch.object(
            Path,
            "lstat",
            new=report_journal_missing,
        ):
            with self.assertRaises(ScenePublicationUnknownError):
                self.manager.recover_project(self.project.project_id)

        self._assert_recovery_tree_unchanged(before, scene)
        self.assertTrue(journal_path.exists())

    def test_serialization_profile_and_strict_canonical_json(self) -> None:
        self.assertEqual(SERIALIZATION_PROFILE, "fatimah-scene-json-v1")
        self.assertEqual(
            canonical_json_bytes({"z": 1, "a": "é", "enabled": True}),
            b'{"a":"\xc3\xa9","enabled":true,"z":1}\n',
        )
        with self.assertRaises(ValueError):
            strict_json_loads(b'{"duplicate":1,"duplicate":2}')
        with self.assertRaises(ValueError):
            strict_json_loads(b'{"number":NaN}')
        with self.assertRaises(ValueError):
            strict_json_loads(b"\xef\xbb\xbf{}")
        with self.assertRaises(UnicodeError):
            canonical_json_bytes({"invalid": "\ud800"})
        with self.assertRaises(SerializationProfileError):
            from engine.scene_manager.transactions import _require_supported_profile

            _require_supported_profile("unknown-profile")

    def test_journal_digests_match_independent_hashlib(self) -> None:
        scene = self.manager.create_scene(
            self.project.project_id,
            "Digest source",
            settings={"fps": 24},
        )
        scene_directory = self.project_directory / "scenes" / scene.scene_id
        scene_path = scene_directory / "scene.json"
        index_path = self.project_directory / "scenes" / "scene_index.json"
        previous_scene_bytes = scene_path.read_bytes()
        previous_index_bytes = index_path.read_bytes()
        original_publish = self.manager.repository.publish_transaction_record
        captured = {}

        def capture_published_record(project_directory, transaction_id, data):
            captured["transaction_id"] = transaction_id
            captured["journal_bytes"] = data
            return original_publish(project_directory, transaction_id, data)

        with mock.patch.object(
            self.manager.repository,
            "publish_transaction_record",
            side_effect=capture_published_record,
        ):
            updated = self.manager.update_scene(
                self.project.project_id,
                scene.scene_id,
                {"name": "Digest target"},
                expected_version=scene.version,
            )

        record = strict_json_loads(captured["journal_bytes"], "captured journal")
        target_scene_bytes = base64.b64decode(
            record["target_scene_bytes_b64"],
            validate=True,
        )
        snapshot_path = (
            scene_directory
            / "versions"
            / "{}.json".format(updated.version)
        )
        published_index_bytes = index_path.read_bytes()
        target_index_bytes = _independent_canonical_json_bytes(
            record["target_index"]
        )
        unsigned_record = dict(record)
        unsigned_record.pop("record_sha256")

        self.assertEqual(
            record["previous_scene_sha256"],
            _independent_sha256(previous_scene_bytes),
        )
        self.assertEqual(
            record["target_scene_sha256"],
            _independent_sha256(target_scene_bytes),
        )
        self.assertEqual(
            record["snapshot_sha256"],
            _independent_sha256(target_scene_bytes),
        )
        self.assertEqual(snapshot_path.read_bytes(), target_scene_bytes)
        self.assertEqual(
            _independent_sha256(snapshot_path.read_bytes()),
            record["snapshot_sha256"],
        )
        self.assertEqual(
            record["previous_index_sha256"],
            _independent_sha256(previous_index_bytes),
        )
        self.assertEqual(record["target_index_sha256"], _independent_sha256(target_index_bytes))
        self.assertEqual(published_index_bytes, target_index_bytes)
        self.assertEqual(
            _independent_sha256(published_index_bytes),
            record["target_index_sha256"],
        )
        self.assertEqual(
            record["record_sha256"],
            _independent_sha256(
                _independent_canonical_json_bytes(unsigned_record)
            ),
        )
        self.assertEqual(
            target_scene_bytes,
            _independent_canonical_json_bytes(record["target_scene"]),
        )

    def test_journal_publication_classifies_verified_absence(self) -> None:
        scene = self.manager.create_scene(self.project.project_id, "Unpublished")
        manifest_path = (
            self.project_directory
            / "scenes"
            / scene.scene_id
            / "scene.json"
        )
        original_manifest = manifest_path.read_bytes()
        with mock.patch.object(
            self.manager.repository,
            "publish_transaction_record",
            side_effect=OSError("injected failure before final publication"),
        ):
            with self.assertRaises(SceneJournalNotPublishedError):
                self.manager.update_scene(
                    self.project.project_id,
                    scene.scene_id,
                    {"name": "Must not commit"},
                    expected_version=scene.version,
                )
        self.assertEqual(manifest_path.read_bytes(), original_manifest)
        self.assertEqual(
            list(
                (
                    self.project_directory
                    / "scenes"
                    / ".transactions"
                ).glob("*.json")
            ),
            [],
        )

    def test_journal_publication_accepts_only_matching_valid_record(self) -> None:
        scene = self.manager.create_scene(self.project.project_id, "Valid journal")
        original_publish = self.manager.repository.publish_transaction_record

        def publish_then_report_error(project_directory, transaction_id, data):
            original_publish(project_directory, transaction_id, data)
            raise OSError("injected error after successful publication")

        with mock.patch.object(
            self.manager.repository,
            "publish_transaction_record",
            side_effect=publish_then_report_error,
        ):
            updated = self.manager.update_scene(
                self.project.project_id,
                scene.scene_id,
                {"name": "Verified commit"},
                expected_version=scene.version,
            )

        self.assertEqual(updated.name, "Verified commit")
        self.assertEqual(updated.version, "0.1.1")
        self.assertEqual(
            list(
                (
                    self.project_directory
                    / "scenes"
                    / ".transactions"
                ).glob("*.json")
            ),
            [],
        )

    def test_journal_publication_unknown_preserves_evidence(self) -> None:
        scene = self.manager.create_scene(self.project.project_id, "Unknown state")
        repository = self.manager.repository
        original_publish = repository.publish_transaction_record
        original_read = repository.read_file_bytes_optional
        state = {}

        def publish_then_raise(project_directory, transaction_id, data):
            state["transaction_id"] = transaction_id
            original_publish(project_directory, transaction_id, data)
            raise OSError("injected post-publication error")

        def deny_journal_inspection(path, allowed_root, allow_hardlinks=False):
            if Path(path).name == "{}.json".format(state.get("transaction_id")):
                raise PermissionError("injected sharing violation")
            return original_read(
                path,
                allowed_root,
                allow_hardlinks=allow_hardlinks,
            )

        manifest_path = (
            self.project_directory
            / "scenes"
            / scene.scene_id
            / "scene.json"
        )
        original_manifest = manifest_path.read_bytes()
        with mock.patch.object(
            repository,
            "publish_transaction_record",
            side_effect=publish_then_raise,
        ), mock.patch.object(
            repository,
            "read_file_bytes_optional",
            side_effect=deny_journal_inspection,
        ):
            with self.assertRaises(ScenePublicationUnknownError):
                self.manager.update_scene(
                    self.project.project_id,
                    scene.scene_id,
                    {"name": "Do not apply while unknown"},
                    expected_version=scene.version,
                )

        journal_path = (
            self.project_directory
            / "scenes"
            / ".transactions"
            / "{}.json".format(state["transaction_id"])
        )
        preserved_journal = journal_path.read_bytes()
        self.assertEqual(manifest_path.read_bytes(), original_manifest)
        self.assertTrue(journal_path.exists())
        self.assertEqual(
            strict_json_loads(preserved_journal)["transaction_id"],
            state["transaction_id"],
        )
        self.manager.recover_project(self.project.project_id)

    def test_journal_publication_corrupt_record_preserves_evidence(self) -> None:
        scene = self.manager.create_scene(self.project.project_id, "Corrupt journal")
        original_publish = self.manager.repository.publish_transaction_record
        state = {}
        corrupt_bytes = b'{"corrupt":true}\n'

        def publish_then_corrupt(project_directory, transaction_id, data):
            state["transaction_id"] = transaction_id
            original_publish(project_directory, transaction_id, data)
            journal_path = (
                self.project_directory
                / "scenes"
                / ".transactions"
                / "{}.json".format(transaction_id)
            )
            journal_path.write_bytes(corrupt_bytes)
            raise OSError("injected post-publication corruption")

        manifest_path = (
            self.project_directory
            / "scenes"
            / scene.scene_id
            / "scene.json"
        )
        original_manifest = manifest_path.read_bytes()
        with mock.patch.object(
            self.manager.repository,
            "publish_transaction_record",
            side_effect=publish_then_corrupt,
        ):
            with self.assertRaises(SceneJournalConflictError):
                self.manager.update_scene(
                    self.project.project_id,
                    scene.scene_id,
                    {"name": "Do not apply corrupt journal"},
                    expected_version=scene.version,
                )

        journal_path = (
            self.project_directory
            / "scenes"
            / ".transactions"
            / "{}.json".format(state["transaction_id"])
        )
        self.assertEqual(journal_path.read_bytes(), corrupt_bytes)
        self.assertEqual(manifest_path.read_bytes(), original_manifest)

    def test_journal_publication_non_regular_entry_is_a_conflict(self) -> None:
        scene = self.manager.create_scene(self.project.project_id, "Journal path conflict")
        transaction_directory = (
            self.project_directory / "scenes" / ".transactions"
        )
        state = {}
        manifest_path = (
            self.project_directory
            / "scenes"
            / scene.scene_id
            / "scene.json"
        )
        original_manifest = manifest_path.read_bytes()

        def publish_directory_in_final_path(project_directory, record_id, data):
            record = strict_json_loads(data, "test journal")
            self.assertEqual(record_id, record["transaction_id"])
            state["final_path"] = (
                transaction_directory / "{}.json".format(record_id)
            )
            transaction_directory.mkdir(parents=True, exist_ok=True)
            state["final_path"].mkdir()
            raise OSError("injected final-path conflict")

        with mock.patch.object(
            self.manager.repository,
            "publish_transaction_record",
            side_effect=publish_directory_in_final_path,
        ):
            with self.assertRaises(SceneJournalConflictError):
                self.manager.update_scene(
                    self.project.project_id,
                    scene.scene_id,
                    {"name": "Do not replace final path"},
                    expected_version=scene.version,
                )

        self.assertTrue(state["final_path"].is_dir())
        self.assertEqual(manifest_path.read_bytes(), original_manifest)

    def test_json_comparison_does_not_confuse_boolean_and_integer(self) -> None:
        from engine.scene_manager.transactions import SceneTransactionJournal

        self.assertFalse(SceneTransactionJournal._strict_equal(True, 1))
        self.assertFalse(SceneTransactionJournal._strict_equal(1, True))
        self.assertTrue(SceneTransactionJournal._strict_equal(True, True))

    def test_process_crashes_recover_create_and_each_update_publication_stage(self) -> None:
        scene_id = str(uuid.uuid4())
        self.assertEqual(
            self._run_crash_process(
                _crash_after_create_journal,
                (str(self.root), self.project.project_id, scene_id),
            ),
            71,
        )
        transaction_directory = (
            self.project_directory / "scenes" / ".transactions"
        )
        published_journal = next(transaction_directory.glob("*.json"))
        leftover_link = transaction_directory / ".scene-tx-leftover.tmp"
        os.link(published_journal, leftover_link)
        self.manager.recover_project(self.project.project_id)
        self.assertFalse(leftover_link.exists())
        created = self.manager.get_scene(self.project.project_id, scene_id)
        self.assertEqual(created.name, "Crash-created scene")
        self.assertFalse(
            any(
                (
                    self.project_directory
                    / "scenes"
                    / ".transactions"
                ).glob("*.json")
            )
        )

        historical_path = (
            self.project_directory
            / "scenes"
            / scene_id
            / "versions"
            / "0.1.0.json"
        )
        original_historical_bytes = historical_path.read_bytes()
        stages = (
            ("journal", "After journal"),
            ("snapshot", "After snapshot"),
            ("manifest", "After manifest"),
            ("index", "After index"),
        )
        for expected_minor, (stage, updated_name) in enumerate(stages, start=1):
            with self.subTest(crash_point=stage):
                current = self.manager.get_scene(self.project.project_id, scene_id)
                self.assertEqual(current.version, "0.1.{}".format(expected_minor - 1))
                exit_code = self._run_crash_process(
                    _crash_during_scene_update,
                    (
                        str(self.root),
                        self.project.project_id,
                        scene_id,
                        current.version,
                        stage,
                        updated_name,
                    ),
                )
                self.assertEqual(exit_code, 72 + (
                    ("journal", "snapshot", "manifest", "index").index(stage)
                ))
                new_manager = _scene_manager_for_root(str(self.root))
                new_manager.recover_project(self.project.project_id)
                recovered = new_manager.get_scene(self.project.project_id, scene_id)
                self.assertEqual(recovered.name, updated_name)
                self.assertEqual(
                    recovered.version,
                    "0.1.{}".format(expected_minor),
                )
                self.assertEqual(
                    historical_path.read_bytes(),
                    original_historical_bytes,
                )
                self.assertFalse(
                    any(
                        (
                            self.project_directory
                            / "scenes"
                            / ".transactions"
                        ).glob("*.json")
                    )
                )
                self.manager = new_manager

    def test_missing_committed_snapshot_is_recreated_from_journal_bytes(self) -> None:
        scene = self.manager.create_scene(self.project.project_id, "Missing snapshot")
        journal_path = self._leave_update_journal(scene, "snapshot")
        record = strict_json_loads(journal_path.read_bytes(), "committed journal")
        snapshot_bytes = base64.b64decode(
            record["target_scene_bytes_b64"],
            validate=True,
        )
        snapshot_path = self.project_directory.joinpath(
            *record["snapshot_relative_path"].split("/")
        )
        self.assertTrue(snapshot_path.exists())
        snapshot_path.unlink()
        self.assertFalse(snapshot_path.exists())

        self.manager.recover_project(self.project.project_id)

        recreated_bytes = snapshot_path.read_bytes()
        self.assertEqual(recreated_bytes, snapshot_bytes)
        self.assertEqual(
            _independent_sha256(recreated_bytes),
            record["snapshot_sha256"],
        )
        self.assertEqual(
            self.manager.get_scene(
                self.project.project_id,
                scene.scene_id,
            ).version,
            record["target_scene"]["version"],
        )
        self.assertFalse(journal_path.exists())

    def test_recovery_rejects_unrecognized_scene_manifest_hash(self) -> None:
        scene = self.manager.create_scene(self.project.project_id, "Manifest conflict")
        journal_path = self._leave_update_journal(scene)
        manifest_path = (
            self.project_directory
            / "scenes"
            / scene.scene_id
            / "scene.json"
        )
        conflict_bytes = b'{"external":"state"}\n'
        manifest_path.write_bytes(conflict_bytes)
        journal_bytes = journal_path.read_bytes()

        with self.assertRaises(SceneTransactionConflictError):
            self.manager.recover_project(self.project.project_id)

        self.assertEqual(manifest_path.read_bytes(), conflict_bytes)
        self.assertEqual(journal_path.read_bytes(), journal_bytes)
        self.assertTrue(journal_path.exists())

    def test_recovery_rejects_unrecognized_scene_index_hash(self) -> None:
        scene = self.manager.create_scene(self.project.project_id, "Index conflict")
        journal_path = self._leave_update_journal(scene)
        index_path = self.project_directory / "scenes" / "scene_index.json"
        conflict_bytes = b'{"external":"index"}\n'
        index_path.write_bytes(conflict_bytes)
        journal_bytes = journal_path.read_bytes()

        with self.assertRaises(SceneTransactionConflictError):
            self.manager.recover_project(self.project.project_id)

        self.assertEqual(index_path.read_bytes(), conflict_bytes)
        self.assertEqual(journal_path.read_bytes(), journal_bytes)
        self.assertTrue(journal_path.exists())

    def test_recovery_distinguishes_corrupt_scene_manifest_from_missing(self) -> None:
        scene = self.manager.create_scene(self.project.project_id, "Corrupt manifest")
        journal_path = self._leave_update_journal(scene)
        manifest_path = (
            self.project_directory
            / "scenes"
            / scene.scene_id
            / "scene.json"
        )
        manifest_path.write_bytes(b"")

        with self.assertRaises(SceneTransactionConflictError) as corrupt_context:
            self.manager.recover_project(self.project.project_id)
        self.assertIn("matches neither", str(corrupt_context.exception))
        self.assertEqual(manifest_path.read_bytes(), b"")
        self.assertTrue(journal_path.exists())

    def test_recovery_distinguishes_missing_scene_manifest_from_corrupt(self) -> None:
        scene = self.manager.create_scene(self.project.project_id, "Missing manifest")
        journal_path = self._leave_update_journal(scene)
        manifest_path = (
            self.project_directory
            / "scenes"
            / scene.scene_id
            / "scene.json"
        )
        manifest_path.unlink()

        with self.assertRaises(SceneTransactionConflictError) as missing_context:
            self.manager.recover_project(self.project.project_id)
        self.assertIn("is missing", str(missing_context.exception))
        self.assertFalse(manifest_path.exists())
        self.assertTrue(journal_path.exists())

    def test_recovery_distinguishes_corrupt_scene_index_from_missing(self) -> None:
        scene = self.manager.create_scene(self.project.project_id, "Corrupt index")
        journal_path = self._leave_update_journal(scene)
        index_path = self.project_directory / "scenes" / "scene_index.json"
        index_path.write_bytes(b"")

        with self.assertRaises(SceneTransactionConflictError) as corrupt_context:
            self.manager.recover_project(self.project.project_id)
        self.assertIn("matches neither", str(corrupt_context.exception))
        self.assertEqual(index_path.read_bytes(), b"")
        self.assertTrue(journal_path.exists())

    def test_recovery_distinguishes_missing_scene_index_from_corrupt(self) -> None:
        scene = self.manager.create_scene(self.project.project_id, "Missing index")
        journal_path = self._leave_update_journal(scene)
        index_path = self.project_directory / "scenes" / "scene_index.json"
        index_path.unlink()

        with self.assertRaises(SceneTransactionConflictError) as missing_context:
            self.manager.recover_project(self.project.project_id)
        self.assertIn("is missing", str(missing_context.exception))
        self.assertFalse(index_path.exists())
        self.assertTrue(journal_path.exists())

    def test_recovery_retries_after_journal_cleanup_interruption(self) -> None:
        scene = self.manager.create_scene(self.project.project_id, "Cleanup retry")
        journal_path = self._leave_update_journal(scene, "index")
        scene_directory = self.project_directory / "scenes" / scene.scene_id
        manifest_path = scene_directory / "scene.json"
        index_path = self.project_directory / "scenes" / "scene_index.json"
        versions_directory = scene_directory / "versions"

        def capture_stable_bytes():
            return {
                "manifest": manifest_path.read_bytes(),
                "index": index_path.read_bytes(),
                "snapshots": {
                    path.name: path.read_bytes()
                    for path in sorted(versions_directory.glob("*.json"))
                },
            }

        recovery_manager = _scene_manager_for_root(str(self.root))
        original_cleanup = recovery_manager.repository.cleanup_transaction_temp_links
        journal_before_recovery = journal_path.read_bytes()
        with mock.patch.object(
            recovery_manager.repository,
            "cleanup_transaction_temp_links",
            side_effect=PermissionError("injected cleanup sharing violation"),
        ):
            with self.assertRaises(SceneRecoveryPendingError):
                recovery_manager.recover_project(self.project.project_id)

        self.assertTrue(journal_path.exists())
        journal_after_interruption = journal_path.read_bytes()
        self.assertEqual(journal_after_interruption, journal_before_recovery)
        stable_before_retry = capture_stable_bytes()
        current_scene = strict_json_loads(stable_before_retry["manifest"])
        self.assertEqual(current_scene["version"], "0.1.1")
        self.assertEqual(len(stable_before_retry["snapshots"]), 2)

        with mock.patch.object(
            recovery_manager.repository,
            "cleanup_transaction_temp_links",
            wraps=original_cleanup,
        ):
            recovery_manager.recover_project(self.project.project_id)

        self.assertFalse(journal_path.exists())
        stable_after_retry = capture_stable_bytes()
        self.assertEqual(stable_after_retry, stable_before_retry)
        self.assertEqual(
            strict_json_loads(manifest_path.read_bytes())["version"],
            "0.1.1",
        )
        self.assertEqual(
            len(list(versions_directory.glob("*.json"))),
            2,
        )
        recovery_manager.recover_project(self.project.project_id)
        self.assertEqual(capture_stable_bytes(), stable_before_retry)

    def test_reorder_preserves_manifest_and_snapshot_bytes(self) -> None:
        first = self.manager.create_scene(self.project.project_id, "First")
        second = self.manager.create_scene(self.project.project_id, "Second")
        scenes_directory = self.project_directory / "scenes"
        index_path = scenes_directory / "scene_index.json"
        before_index = index_path.read_bytes()
        stable_scene_files = {}
        for scene in (first, second):
            scene_directory = scenes_directory / scene.scene_id
            stable_scene_files[scene.scene_id] = {
                "manifest": (scene_directory / "scene.json").read_bytes(),
                "snapshots": {
                    path.name: path.read_bytes()
                    for path in sorted((scene_directory / "versions").glob("*.json"))
                },
            }
        before_versions = {
            scene.scene_id: self.manager.list_scene_versions(
                self.project.project_id,
                scene.scene_id,
            )
            for scene in (first, second)
        }
        order = [second.scene_id, first.scene_id]
        self.assertEqual(
            self._run_crash_process(
                _crash_after_reorder_journal,
                (str(self.root), self.project.project_id, order),
            ),
            76,
        )
        recovered_manager = _scene_manager_for_root(str(self.root))
        recovered_manager.recover_project(self.project.project_id)
        self.assertEqual(
            [
                scene.scene_id
                for scene in recovered_manager.list_scenes(self.project.project_id)
            ],
            order,
        )
        for scene in (first, second):
            self.assertEqual(
                recovered_manager.list_scene_versions(
                    self.project.project_id,
                    scene.scene_id,
                ),
                before_versions[scene.scene_id],
            )
            scene_directory = scenes_directory / scene.scene_id
            self.assertEqual(
                (scene_directory / "scene.json").read_bytes(),
                stable_scene_files[scene.scene_id]["manifest"],
            )
            self.assertEqual(
                {
                    path.name: path.read_bytes()
                    for path in sorted((scene_directory / "versions").glob("*.json"))
                },
                stable_scene_files[scene.scene_id]["snapshots"],
            )
        self.assertNotEqual(index_path.read_bytes(), before_index)
        self.assertEqual(
            list(
                (scenes_directory / ".transactions").glob("*.json")
            ),
            [],
        )

    def test_two_processes_conflict_on_the_same_expected_version(self) -> None:
        scene = self.manager.create_scene(self.project.project_id, "Concurrent")
        context = multiprocessing.get_context("spawn")
        entered = context.Event()
        release = context.Event()
        results = context.Queue()
        first = context.Process(
            target=_first_contended_scene_update,
            args=(
                str(self.root),
                self.project.project_id,
                scene.scene_id,
                scene.version,
                entered,
                release,
                results,
            ),
        )
        second = context.Process(
            target=_second_contended_scene_update,
            args=(
                str(self.root),
                self.project.project_id,
                scene.scene_id,
                scene.version,
                results,
            ),
        )
        first.start()
        self.assertTrue(entered.wait(10.0), "First process did not hold the scene lock.")
        second.start()
        self.assertEqual(results.get(timeout=10.0), "second-attempting")
        time.sleep(0.25)
        self.assertTrue(first.is_alive())
        self.assertTrue(second.is_alive(), "Second process passed the held lock.")
        with self.assertRaises(Empty):
            results.get(timeout=0.2)
        release.set()
        first.join(15.0)
        second.join(15.0)
        if first.is_alive():
            first.terminate()
            first.join(5.0)
        if second.is_alive():
            second.terminate()
            second.join(5.0)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        outcomes = {results.get(timeout=5.0), results.get(timeout=5.0)}
        self.assertEqual(outcomes, {"first-updated", "second-conflict"})
        current = self.manager.get_scene(self.project.project_id, scene.scene_id)
        self.assertEqual(current.name, "First process")
        self.assertEqual(current.version, "0.1.1")

    def test_incomplete_temporary_files_are_ignored_and_preserved(self) -> None:
        scene = self.manager.create_scene(self.project.project_id, "Temporary files")
        transaction_directory = (
            self.project_directory / "scenes" / ".transactions"
        )
        transaction_directory.mkdir(parents=True, exist_ok=True)
        orphan = transaction_directory / ".scene-tx-abandoned.tmp"
        orphan.write_bytes(b"incomplete")
        versions_directory = (
            self.project_directory
            / "scenes"
            / scene.scene_id
            / "versions"
        )
        snapshot_temp = versions_directory / ".scene-tx-interrupted.tmp"
        snapshot_temp.write_bytes(b"incomplete snapshot")
        scenes = self.manager.list_scenes(self.project.project_id)
        self.assertEqual([item.scene_id for item in scenes], [scene.scene_id])
        self.assertEqual(self.manager.check_integrity(self.project.project_id), ())
        self.assertEqual(orphan.read_bytes(), b"incomplete")
        self.assertEqual(snapshot_temp.read_bytes(), b"incomplete snapshot")

    def test_conflicting_snapshot_preserves_committed_journal_and_prior_scene(self) -> None:
        scene = self.manager.create_scene(self.project.project_id, "Prior state")
        self.assertEqual(
            self._run_crash_process(
                _crash_during_scene_update,
                (
                    str(self.root),
                    self.project.project_id,
                    scene.scene_id,
                    scene.version,
                    "journal",
                    "Target state",
                ),
            ),
            72,
        )
        target_snapshot = (
            self.project_directory
            / "scenes"
            / scene.scene_id
            / "versions"
            / "0.1.1.json"
        )
        conflict_bytes = b"unrelated snapshot data"
        target_snapshot.write_bytes(conflict_bytes)
        transaction_directory = (
            self.project_directory / "scenes" / ".transactions"
        )
        with self.assertRaises(SceneTransactionConflictError):
            self.manager.recover_project(self.project.project_id)
        self.assertEqual(target_snapshot.read_bytes(), conflict_bytes)
        self.assertEqual(
            self.manager.repository.read_scene(
                self.project_directory,
                scene.scene_id,
            )["name"],
            "Prior state",
        )
        self.assertEqual(len(list(transaction_directory.glob("*.json"))), 1)

    def test_committed_update_recovers_after_project_archival_without_new_writes(self) -> None:
        scene = self.manager.create_scene(self.project.project_id, "Before archive")
        self.assertEqual(
            self._run_crash_process(
                _crash_during_scene_update,
                (
                    str(self.root),
                    self.project.project_id,
                    scene.scene_id,
                    scene.version,
                    "journal",
                    "Committed before archive",
                ),
            ),
            72,
        )
        self.manager.project_manager.archive_project(self.project.project_id)
        recovered_manager = _scene_manager_for_root(str(self.root))
        recovered = recovered_manager.get_scene(
            self.project.project_id,
            scene.scene_id,
        )
        self.assertEqual(recovered.name, "Committed before archive")
        self.assertEqual(recovered.version, "0.1.1")
        with self.assertRaises(ProjectArchivedError):
            recovered_manager.update_scene(
                self.project.project_id,
                scene.scene_id,
                {"name": "Must remain read-only"},
                expected_version=recovered.version,
            )

    def test_malformed_published_journal_is_not_treated_as_missing(self) -> None:
        transaction_directory = (
            self.project_directory / "scenes" / ".transactions"
        )
        transaction_directory.mkdir(parents=True)
        transaction_id = str(uuid.uuid4())
        journal = transaction_directory / "{}.json".format(transaction_id)
        journal.write_bytes(b"")
        with self.assertRaises(SceneTransactionConflictError):
            self.manager.list_scenes(self.project.project_id)
        self.assertEqual(journal.read_bytes(), b"")

    def test_active_index_migration_preserves_order_but_archived_read_is_read_only(self) -> None:
        first = self.manager.create_scene(self.project.project_id, "First")
        second = self.manager.create_scene(self.project.project_id, "Second")
        index_path = self.project_directory / "scenes" / "scene_index.json"
        index = json.loads(index_path.read_text(encoding="utf-8"))
        legacy = {
            "project_id": index["project_id"],
            "updated_at": index["updated_at"],
            "scenes": [
                {"scene_id": item["scene_id"], "order": item["order"]}
                for item in index["scenes"]
            ],
        }
        index_path.write_text(json.dumps(legacy), encoding="utf-8")
        self.assertEqual(
            [scene.scene_id for scene in self.manager.list_scenes(self.project.project_id)],
            [first.scene_id, second.scene_id],
        )
        migrated = json.loads(index_path.read_text(encoding="utf-8"))
        self.assertEqual(migrated["schema_version"], 2)

        self.project_manager_archive(self.project.project_id)
        legacy = {
            "project_id": migrated["project_id"],
            "updated_at": migrated["updated_at"],
            "scenes": [
                {"scene_id": item["scene_id"], "order": item["order"]}
                for item in migrated["scenes"]
            ],
        }
        index_path.write_text(json.dumps(legacy), encoding="utf-8")
        before = index_path.read_bytes()
        listed = self.manager.list_scenes(self.project.project_id)
        self.assertEqual(len(listed), 2)
        self.assertEqual(index_path.read_bytes(), before)

    def project_manager_archive(self, project_id: str) -> None:
        self.manager.project_manager.archive_project(project_id)

    def test_symlinked_scene_directory_is_rejected_without_touching_target(self) -> None:
        scenes_directory = self.project_directory / "scenes"
        scenes_directory.mkdir(exist_ok=True)
        outside = self.root / "outside-scene"
        outside.mkdir()
        sentinel = outside / "sentinel.txt"
        sentinel.write_text("unchanged", encoding="utf-8")
        scene_link = scenes_directory / str(uuid.uuid4())
        try:
            scene_link.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError) as error:
            self.skipTest("Windows did not permit a test symlink: {}".format(error))

        with self.assertRaises(SceneStorageError):
            self.manager.list_scenes(self.project.project_id)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "unchanged")

