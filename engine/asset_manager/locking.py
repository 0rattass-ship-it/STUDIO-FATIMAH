"""Cross-process locking for mutations to the asset library."""

import os
import stat
import time
from pathlib import Path
from typing import BinaryIO, Optional, Union

from engine.asset_manager.exceptions import AssetLockError
from engine.core.path_manager import resolve_project_path

PathInput = Union[str, Path]


class AssetLibraryLock:
    """Lock one asset-library lock file across threads and processes."""

    def __init__(
        self,
        root: PathInput,
        asset_library: PathInput,
        timeout: float = 30.0,
    ) -> None:
        self.root = Path(root)
        self.asset_library = Path(asset_library)
        self.path = self.asset_library / ".asset-manager.lock"
        self.timeout = timeout
        self._handle: Optional[BinaryIO] = None
        self._platform: Optional[str] = None

    def __enter__(self) -> "AssetLibraryLock":
        lock_path = resolve_project_path(
            self.root,
            self.path,
            allowed_root=self.asset_library,
        )
        descriptor = self._open_lock_file(lock_path)
        try:
            self._verify_open_file(lock_path, descriptor)
            if os.fstat(descriptor).st_size == 0:
                os.lseek(descriptor, 0, os.SEEK_SET)
                os.write(descriptor, b"\0")
            self._handle = os.fdopen(descriptor, "r+b", buffering=0)
            descriptor = -1
            self._acquire()
            return self
        except (AssetLockError, OSError):
            if self._handle is not None:
                self._handle.close()
                self._handle = None
            if descriptor >= 0:
                os.close(descriptor)
            raise

    def __exit__(self, exception_type, exception, traceback) -> bool:
        if self._handle is None or self._platform is None:
            return False
        try:
            self._handle.seek(0)
            if self._platform == "windows":
                import msvcrt

                msvcrt.locking(
                    self._handle.fileno(),
                    msvcrt.LK_UNLCK,
                    1,
                )
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        except OSError as error:
            raise AssetLockError(
                "Could not release asset-library lock {}: {}".format(
                    self.path, error
                )
            ) from error
        finally:
            self._handle.close()
            self._handle = None
            self._platform = None
        return False

    @staticmethod
    def _open_lock_file(path: Path) -> int:
        binary_flag = getattr(os, "O_BINARY", 0)
        flags = os.O_RDWR | binary_flag
        try:
            return os.open(
                str(path),
                flags | os.O_CREAT | os.O_EXCL,
                0o600,
            )
        except FileExistsError:
            resolve_project_path(path.parents[1], path, path.parent)
            try:
                return os.open(str(path), flags)
            except OSError as error:
                raise AssetLockError(
                    "Could not open asset-library lock {}: {}".format(path, error)
                ) from error
        except OSError as error:
            raise AssetLockError(
                "Could not create asset-library lock {}: {}".format(path, error)
            ) from error

    @staticmethod
    def _verify_open_file(path: Path, descriptor: int) -> None:
        try:
            path_info = os.stat(str(path), follow_symlinks=False)
            descriptor_info = os.fstat(descriptor)
        except OSError as error:
            raise AssetLockError(
                "Could not verify asset-library lock {}: {}".format(path, error)
            ) from error

        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if (
            not stat.S_ISREG(descriptor_info.st_mode)
            or stat.S_ISLNK(path_info.st_mode)
            or getattr(path_info, "st_file_attributes", 0) & reparse_flag
            or path_info.st_nlink != 1
            or not os.path.samestat(path_info, descriptor_info)
        ):
            raise AssetLockError(
                "Asset-library lock is not a regular, non-reparse file: {}".format(
                    path
                )
            )

    def _acquire(self) -> None:
        if self._handle is None:
            raise AssetLockError("Asset-library lock file is not open.")
        if os.name == "nt":
            import msvcrt

            self._platform = "windows"
            lock_call = lambda: msvcrt.locking(
                self._handle.fileno(), msvcrt.LK_NBLCK, 1
            )
        else:
            import fcntl

            self._platform = "posix"
            lock_call = lambda: fcntl.flock(
                self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB
            )

        deadline = time.monotonic() + self.timeout
        last_error = None
        while time.monotonic() < deadline:
            try:
                self._handle.seek(0)
                lock_call()
                return
            except OSError as error:
                last_error = error
                time.sleep(0.05)

        raise AssetLockError(
            "Timed out waiting for asset-library lock {}: {}".format(
                self.path, last_error
            )
        )
