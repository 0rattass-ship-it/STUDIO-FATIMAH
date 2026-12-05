"""Unit tests for Asset Manager v0.1."""

import logging
import multiprocessing
import tempfile
import unittest
from pathlib import Path
from typing import Dict
from unittest import mock

from engine.asset_manager import (
    AssetCommittedIndexError,
    AssetFileMissingError,
    Asset,
    AssetManager,
    AssetStorageError,
    AssetValidationError,
    AssetVersionError,
    DuplicateAssetError,
    IndexRebuildError,
)
from engine.asset_manager.exceptions import AssetIndexError
from engine.core.path_manager import PathManager


def _register_from_process(root: str, queue) -> None:
    project = Path(root)
    path_config = {
        "config": "config",
        "asset_library": "asset_library",
        "projects": "projects",
        "output": "output",
        "logs": "logs",
    }
    logger = logging.getLogger("asset-manager-process-test")
    logger.addHandler(logging.NullHandler())
    manager = AssetManager(
        path_manager=PathManager(path_config, root=project),
        logger=logger,
    )
    try:
        manager.register_asset(
            {
                "asset_id": "concurrent-asset",
                "name": "Concurrent asset",
                "category": "characters",
                "description": "Concurrent identity test.",
                "version": "1.0.0",
                "metadata": {},
            },
            project / "incoming" / "source.bin",
        )
    except DuplicateAssetError:
        queue.put("duplicate")
    except Exception as error:
        queue.put("error: {}".format(error))
    else:
        queue.put("registered")


class AssetManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(
            prefix="asset-manager-", dir=str(Path(__file__).resolve().parent)
        )
        self.root = Path(self.temp_dir.name)
        self.path_config = {
            "config": "config",
            "asset_library": "asset_library",
            "projects": "projects",
            "output": "output",
            "logs": "logs",
        }
        for relative in self.path_config.values():
            (self.root / relative).mkdir(parents=True, exist_ok=True)
        (self.root / "config" / "settings").mkdir(parents=True, exist_ok=True)
        for category in (
            "characters",
            "environments",
            "architecture",
            "props",
            "materials",
            "rigs",
            "animations",
            "cameras",
            "lighting",
        ):
            (self.root / "asset_library" / category).mkdir(
                parents=True, exist_ok=True
            )

        test_logger = logging.getLogger(
            "fatimah_studio.tests.asset_manager.{}".format(id(self))
        )
        test_logger.addHandler(logging.NullHandler())
        self.manager = AssetManager(
            path_manager=PathManager(self.path_config, root=self.root),
            logger=test_logger,
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_registers_asset_and_writes_version_manifest_and_index(self) -> None:
        source = self.create_source("character.bin", b"character-v1")
        preview = self.create_source("character.png", b"preview-v1")

        asset = self.manager.register_asset(
            self.asset_data("character-001"), source, preview_path=preview
        )

        self.assertEqual(asset.category, "characters")
        self.assertTrue((self.root / asset.file_path).is_file())
        self.assertEqual((self.root / asset.file_path).read_bytes(), b"character-v1")
        self.assertIsNotNone(asset.preview_path)
        self.assertEqual(
            (self.root / asset.preview_path).read_bytes(),
            b"preview-v1",
        )
        self.assertTrue(self.manifest_path(asset).is_file())
        self.assertTrue((self.root / "asset_library" / "index.json").is_file())

    def test_rejects_duplicate_asset_id_even_in_another_category(self) -> None:
        first_source = self.create_source("first.bin", b"first")
        second_source = self.create_source("second.bin", b"second")
        self.manager.register_asset(self.asset_data("shared-asset"), first_source)
        duplicate = self.asset_data("shared-asset", category="props")

        with self.assertRaises(DuplicateAssetError):
            self.manager.register_asset(duplicate, second_source)

    def test_reads_asset_and_searches_by_text_and_category(self) -> None:
        character = self.manager.register_asset(
            self.asset_data("character-002", name="Blue Hero"),
            self.create_source("hero.bin", b"hero"),
        )
        prop = self.manager.register_asset(
            self.asset_data(
                "prop-001",
                category="props",
                name="Blue Lantern",
            ),
            self.create_source("lantern.bin", b"lantern"),
        )

        loaded = self.manager.get_asset(character.asset_id)
        category_results = self.manager.search(category="characters")
        text_results = self.manager.search(query="lantern")

        self.assertEqual(loaded, character)
        self.assertEqual(
            [asset.asset_id for asset in category_results],
            ["character-002"],
        )
        self.assertEqual([asset.asset_id for asset in text_results], [prop.asset_id])

    def test_validates_asset_data_and_paths(self) -> None:
        source = self.create_source("invalid-category.bin", b"data")
        invalid = self.asset_data("invalid-category", category="vehicles")

        with self.assertRaisesRegex(AssetValidationError, "category"):
            self.manager.register_asset(invalid, source)

        invalid_version = self.asset_data("invalid-version")
        invalid_version["version"] = "v1"
        with self.assertRaisesRegex(AssetValidationError, "version"):
            self.manager.register_asset(invalid_version, source)

        valid = self.manager.register_asset(
            self.asset_data("valid-003"),
            self.create_source("valid.bin", b"valid"),
        )
        self.assertEqual(
            self.manager.validate_asset(valid.asset_id, valid.version),
            valid,
        )

    def test_adds_new_version_without_replacing_previous_version(self) -> None:
        first_source = self.create_source("model-v1.bin", b"version-one")
        first = self.manager.register_asset(
            self.asset_data("versioned-asset"), first_source
        )
        second_source = self.create_source("model-v2.bin", b"version-two")

        second = self.manager.register_version(
            first.asset_id,
            "1.1.0",
            second_source,
            metadata={"quality": "high"},
        )

        self.assertEqual(
            self.manager.list_versions(first.asset_id),
            ["1.0.0", "1.1.0"],
        )
        self.assertEqual(
            (
                self.root
                / self.manager.get_asset(first.asset_id, "1.0.0").file_path
            ).read_bytes(),
            b"version-one",
        )
        self.assertEqual((self.root / second.file_path).read_bytes(), b"version-two")
        self.assertTrue(self.manifest_path(first).is_file())
        self.assertTrue(self.manifest_path(second).is_file())
        with self.assertRaises(AssetVersionError):
            self.manager.register_version(
                first.asset_id, "1.0.1", second_source
            )

    def test_detects_missing_version_payload(self) -> None:
        asset = self.manager.register_asset(
            self.asset_data("missing-payload"),
            self.create_source("payload.bin", b"payload"),
        )
        (self.root / asset.file_path).unlink()

        issues = self.manager.check_integrity(asset.asset_id)

        self.assertEqual(len(issues), 1)
        self.assertIn("payload.bin", issues[0])
        with self.assertRaises(AssetFileMissingError):
            self.manager.validate_asset(asset.asset_id)

    def test_rebuilds_index_from_asset_manifests(self) -> None:
        asset = self.manager.register_asset(
            self.asset_data("rebuild-asset"),
            self.create_source("rebuild.bin", b"rebuild"),
        )
        index_path = self.root / "asset_library" / "index.json"
        index_path.unlink()

        rebuilt = self.manager.rebuild_index()

        self.assertEqual(rebuilt["schema_version"], 1)
        self.assertEqual(rebuilt["assets"][0]["asset_id"], asset.asset_id)
        self.assertEqual(self.manager.search()[0].asset_id, asset.asset_id)

    def test_rejects_source_paths_outside_the_project_root(self) -> None:
        outside_source = self.root.parent / "outside-source.bin"

        with self.assertRaisesRegex(AssetValidationError, "outside the studio root"):
            self.manager.register_asset(
                self.asset_data("outside-path"),
                outside_source,
            )

    def test_rejects_source_path_traversal(self) -> None:
        traversal_path = Path("..") / ".." / "outside-source.bin"

        with self.assertRaisesRegex(AssetValidationError, "outside the studio root"):
            self.manager.register_asset(
                self.asset_data("path-traversal"),
                traversal_path,
            )

    def test_cleans_only_orphan_staging_before_rebuilding_index(self) -> None:
        asset = self.manager.register_asset(
            self.asset_data("staging-cleanup"),
            self.create_source("staging.bin", b"valid"),
        )
        staging_root = self.root / "asset_library" / ".staging"
        orphan = staging_root / "stage-orphan"
        orphan.mkdir(parents=True)
        (orphan / "asset.json").write_text("{}", encoding="utf-8")
        legacy_orphan = (
            self.root
            / "asset_library"
            / asset.category
            / asset.asset_id
            / "versions"
            / ".staging-old"
        )
        legacy_orphan.mkdir()
        (legacy_orphan / "asset.json").write_text("{}", encoding="utf-8")

        directories, diagnostics = self.manager.repository.version_directories()
        self.assertEqual(len(directories), 1)
        self.assertEqual(diagnostics, [])
        self.manager.rebuild_index()

        self.assertFalse(orphan.exists())
        self.assertFalse(legacy_orphan.exists())
        self.assertEqual(self.manager.get_asset(asset.asset_id), asset)

    def test_failed_copy_cleans_staging_and_preserves_previous_version(self) -> None:
        first = self.manager.register_asset(
            self.asset_data("copy-failure"),
            self.create_source("copy-v1.bin", b"previous-version"),
        )
        second_source = self.create_source("copy-v2.bin", b"new-version")

        def partial_copy(source, destination) -> None:
            destination.write(b"partial")
            raise OSError("injected copy failure")

        with mock.patch(
            "engine.asset_manager.repository.shutil.copyfileobj",
            side_effect=partial_copy,
        ):
            with self.assertRaises(AssetStorageError):
                self.manager.register_version(
                    first.asset_id,
                    "1.1.0",
                    second_source,
                )

        previous_path = self.root / first.file_path
        self.assertEqual(previous_path.read_bytes(), b"previous-version")
        self.assertEqual(self.manager.list_versions(first.asset_id), ["1.0.0"])
        staging_root = self.root / "asset_library" / ".staging"
        self.assertEqual(list(staging_root.iterdir()), [])

    def test_failed_publication_move_preserves_previous_version(self) -> None:
        first = self.manager.register_asset(
            self.asset_data("move-failure"),
            self.create_source("move-v1.bin", b"previous-version"),
        )

        with mock.patch(
            "engine.asset_manager.repository.os.rename",
            side_effect=OSError("injected publication failure"),
        ):
            with self.assertRaises(AssetStorageError):
                self.manager.register_version(
                    first.asset_id,
                    "1.1.0",
                    self.create_source("move-v2.bin", b"new-version"),
                )

        self.assertEqual(
            (self.root / first.file_path).read_bytes(),
            b"previous-version",
        )
        self.assertEqual(self.manager.list_versions(first.asset_id), ["1.0.0"])
        staging_root = self.root / "asset_library" / ".staging"
        self.assertEqual(list(staging_root.iterdir()), [])

    def test_rejects_same_asset_id_registered_concurrently(self) -> None:
        self.create_source("source.bin", b"concurrent")
        context = multiprocessing.get_context("spawn")
        queue = context.Queue()
        processes = [
            context.Process(
                target=_register_from_process,
                args=(str(self.root), queue),
            )
            for _ in range(2)
        ]
        try:
            for process in processes:
                process.start()
            outcomes = [queue.get(timeout=30) for _ in processes]
            for process in processes:
                process.join(timeout=30)
                self.assertEqual(process.exitcode, 0)
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                    process.join()
            queue.close()

        self.assertCountEqual(outcomes, ["registered", "duplicate"])
        self.assertEqual(
            self.manager.list_versions("concurrent-asset"),
            ["1.0.0"],
        )

    def test_missing_manifest_is_reported_without_replacing_index(self) -> None:
        asset = self.manager.register_asset(
            self.asset_data("missing-manifest"),
            self.create_source("missing-manifest.bin", b"payload"),
        )
        index_path = self.root / "asset_library" / "index.json"
        original_index = index_path.read_bytes()
        self.manifest_path(asset).unlink()

        with self.assertRaises(IndexRebuildError) as raised:
            self.manager.rebuild_index()

        self.assertIn("Missing asset manifest", str(raised.exception))
        self.assertEqual(index_path.read_bytes(), original_index)

    def test_corrupt_manifest_is_reported_without_replacing_index(self) -> None:
        asset = self.manager.register_asset(
            self.asset_data("corrupt-manifest"),
            self.create_source("corrupt-manifest.bin", b"payload"),
        )
        index_path = self.root / "asset_library" / "index.json"
        original_index = index_path.read_bytes()
        self.manifest_path(asset).write_text("{ invalid", encoding="utf-8")

        with self.assertRaises(IndexRebuildError) as raised:
            self.manager.rebuild_index()

        self.assertIn("Could not load asset manifest", str(raised.exception))
        self.assertEqual(index_path.read_bytes(), original_index)

    def test_rejects_reparse_source_path(self) -> None:
        source = self.create_source("reparse.bin", b"payload")
        from engine.core import path_manager as path_manager_module

        original_check = path_manager_module._is_reparse_point

        def reject_source(path: Path) -> bool:
            if path == source:
                return True
            return original_check(path)

        with mock.patch.object(
            path_manager_module,
            "_is_reparse_point",
            side_effect=reject_source,
        ):
            with self.assertRaisesRegex(AssetValidationError, "reparse point"):
                self.manager.register_asset(
                    self.asset_data("reparse-source"),
                    source,
                )

    def test_rejects_nan_and_invalid_rfc3339_timestamps(self) -> None:
        asset = self.manager.register_asset(
            self.asset_data("strict-json"),
            self.create_source("strict-json.bin", b"payload"),
        )
        non_finite = asset.to_dict()
        non_finite["metadata"] = {"measurement": float("nan")}
        with self.assertRaisesRegex(AssetValidationError, "JSON-serializable"):
            self.manager.validator.validate_record(non_finite)

        invalid_timestamp = asset.to_dict()
        invalid_timestamp["created_at"] = "2024-03-01 12:00:00Z"
        with self.assertRaisesRegex(AssetValidationError, "RFC 3339"):
            self.manager.validator.validate_record(invalid_timestamp)

    def test_reports_committed_version_when_index_update_fails(self) -> None:
        first = self.manager.register_asset(
            self.asset_data("index-failure"),
            self.create_source("index-v1.bin", b"previous-version"),
        )
        index_path = self.root / "asset_library" / "index.json"
        original_index = index_path.read_bytes()

        with mock.patch.object(
            self.manager.index,
            "write",
            side_effect=AssetIndexError("injected index failure"),
        ):
            with self.assertRaises(AssetCommittedIndexError):
                self.manager.register_version(
                    first.asset_id,
                    "1.1.0",
                    self.create_source("index-v2.bin", b"new-version"),
                )

        self.assertEqual(index_path.read_bytes(), original_index)
        self.assertEqual(
            self.manager.list_versions(first.asset_id),
            ["1.0.0", "1.1.0"],
        )
        self.assertEqual(
            (self.root / first.file_path).read_bytes(),
            b"previous-version",
        )
        rebuilt = self.manager.rebuild_index()
        self.assertEqual(rebuilt["assets"][0]["latest_version"], "1.1.0")

    def create_source(self, name: str, content: bytes) -> Path:
        source_dir = self.root / "incoming"
        source_dir.mkdir(exist_ok=True)
        source = source_dir / name
        source.write_bytes(content)
        return source

    @staticmethod
    def asset_data(
        asset_id: str,
        category: str = "characters",
        name: str = "Test asset",
    ) -> Dict[str, object]:
        return {
            "asset_id": asset_id,
            "name": name,
            "category": category,
            "description": "Asset created in a unit test.",
            "version": "1.0.0",
            "metadata": {"source": "unit-test"},
        }

    def manifest_path(self, asset: Asset) -> Path:
        return (
            self.root
            / "asset_library"
            / asset.category
            / asset.asset_id
            / "versions"
            / asset.version
            / "asset.json"
        )


if __name__ == "__main__":
    unittest.main()
