"""Cross-process serialization for Project Manager mutations."""

import os
import stat
import threading
import time
from pathlib import Path
from typing import BinaryIO, Optional, Union

from engine.core.error_handler import PathValidationError
from engine.core.path_manager import resolve_project_path

PathInput = Union[str, Path]
_THREAD_LOCK = threading.RLock()


class ProjectLockError(RuntimeError):
    """Raised when the project catalog lock cannot be acquired or released."""


class ProjectLibraryLock:
    """Serialize project catalog writes in threads and across processes."""

    def __init__(
        self,
        root: PathInput,
        projects_dir: PathInput,
        timeout: float = 30.0,
    ) -> None:
        self.root = Path(root)
        self.projects_dir = Path(projects_dir)
        self.path = self.projects_dir / ".project-manager.lock"
        self.timeout = timeout
        self._handle: Optional[BinaryIO] = None
        self._platform: Optional[str] = None
        self._thread_locked = False

    def __enter__(self) -> "ProjectLibraryLock":
        _THREAD_LOCK.acquire()
        self._thread_locked = True
        try:
            lock_path = resolve_project_path(
                self.root, self.path, allowed_root=self.projects_dir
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
            except (OSError, ProjectLockError):
                if self._handle is not None:
                    self._handle.close()
                    self._handle = None
                if descriptor >= 0:
                    os.close(descriptor)
                raise
        except (OSError, PathValidationError, ProjectLockError) as error:
            self._release_thread_lock()
            if isinstance(error, ProjectLockError):
                raise
            raise ProjectLockError(
                "Could not acquire project catalog lock {}: {}".format(
                    self.path, error
                )
            ) from error
        return self

    def __exit__(self, exception_type, exception, traceback) -> bool:
        try:
            if self._handle is None or self._platform is None:
                return False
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
            raise ProjectLockError(
                "Could not release project catalog lock {}: {}".format(
                    self.path, error
                )
            ) from error
        finally:
            if self._handle is not None:
                self._handle.close()
                self._handle = None
            self._platform = None
            self._release_thread_lock()
        return False

    def _release_thread_lock(self) -> None:
        if self._thread_locked:
            self._thread_locked = False
            _THREAD_LOCK.release()

    @staticmethod
    def _open_lock_file(path: Path) -> int:
        flags = os.O_RDWR | getattr(os, "O_BINARY", 0)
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
                raise ProjectLockError(
                    "Could not open project catalog lock {}: {}".format(path, error)
                ) from error
        except OSError as error:
            raise ProjectLockError(
                "Could not create project catalog lock {}: {}".format(path, error)
            ) from error

    @staticmethod
    def _verify_open_file(path: Path, descriptor: int) -> None:
        try:
            path_info = os.stat(str(path), follow_symlinks=False)
            descriptor_info = os.fstat(descriptor)
        except OSError as error:
            raise ProjectLockError(
                "Could not verify project catalog lock {}: {}".format(path, error)
            ) from error

        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if (
            not stat.S_ISREG(descriptor_info.st_mode)
            or stat.S_ISLNK(path_info.st_mode)
            or getattr(path_info, "st_file_attributes", 0) & reparse_flag
            or path_info.st_nlink != 1
            or not os.path.samestat(path_info, descriptor_info)
        ):
            raise ProjectLockError(
                "Project catalog lock is not a regular, non-reparse file: {}".format(
                    path
                )
            )

    def _acquire(self) -> None:
        if self._handle is None:
            raise ProjectLockError("Project catalog lock file is not open.")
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

        raise ProjectLockError(
            "Timed out waiting for project catalog lock {}: {}".format(
                self.path, last_error
            )
        )
