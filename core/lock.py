from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from core.config import BASE_DIR
from core.logger import setup_logger

LOCK_FILE = BASE_DIR / "bot.lock"
logger = setup_logger("core.lock")

_WIN_LOCK_OFFSET = 0x40000000


def _try_lock_fd(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_fd(fd: int) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


class SingleInstanceLock:
    def __init__(self, lock_path: Path = LOCK_FILE) -> None:
        self.lock_path = lock_path
        self._acquired = False
        self._fd: int | None = None

    def _open_lock_fd(self) -> int:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(3):
            try:
                return os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.05)
        raise RuntimeError("Unreachable lock open retry state")

    def _log_existing_owner_pid(self) -> None:
        try:
            content = self.lock_path.read_text(encoding="utf-8").strip()
            if content.isascii() and content.isdigit():
                logger.warning(f"Another instance is already running with PID {content}.")
        except OSError:
            pass

    def _record_current_pid(self, fd: int, current_pid: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        content = os.read(fd, 64).decode("utf-8", errors="replace").strip()
        old_pid = int(content) if (content.isascii() and content.isdigit()) else None
        if old_pid is not None and old_pid != current_pid:
            logger.info(f"Replacing stale lock PID {old_pid} after acquiring exclusive OS file lock.")
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, str(current_pid).encode("utf-8"))

    def acquire(self) -> bool:
        if self._acquired:
            return True

        current_pid = os.getpid()
        fd_opened: int | None = None
        try:
            fd_opened = self._open_lock_fd()
            try:
                _try_lock_fd(fd_opened)
            except OSError:
                self._log_existing_owner_pid()
                os.close(fd_opened)
                return False

            self._record_current_pid(fd_opened, current_pid)
            self._fd = fd_opened
            self._acquired = True
            return True
        except Exception as e:
            logger.error(f"Failed to create lock file {self.lock_path}: {e}")
            if fd_opened is not None:
                _unlock_fd(fd_opened)
                try:
                    os.close(fd_opened)
                except OSError:
                    pass
            return False

    def _matches_owner_pid(self) -> bool:
        try:
            if self._fd is not None:
                os.lseek(self._fd, 0, os.SEEK_SET)
                content = os.read(self._fd, 64).decode("utf-8", errors="replace").strip()
                return content == str(os.getpid())
            if self.lock_path.exists():
                return self.lock_path.read_text(encoding="utf-8").strip() == str(os.getpid())
        except OSError:
            pass
        return False

    def _unlink_lock_quietly(self) -> None:
        try:
            self.lock_path.unlink(missing_ok=True)
        except OSError:
            pass

    def release(self) -> None:
        if not self._acquired and self._fd is None:
            return

        matches_owner = self._matches_owner_pid()
        try:
            if sys.platform != "win32" and matches_owner:
                self._unlink_lock_quietly()
        finally:
            if self._fd is not None:
                _unlock_fd(self._fd)
                try:
                    os.close(self._fd)
                except OSError:
                    pass
                self._fd = None
            self._acquired = False

        if sys.platform == "win32" and matches_owner:
            self._unlink_lock_quietly()

    @staticmethod
    def _is_pid_running(pid: int) -> bool:
        if pid <= 0:
            return False
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            SYNCHRONIZE = 0x00100000
            STILL_ACTIVE = 259

            process = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid)
            if not process:
                process = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
            if process:
                try:
                    exit_code = wintypes.DWORD()
                    if kernel32.GetExitCodeProcess(process, ctypes.byref(exit_code)):
                        return exit_code.value == STILL_ACTIVE
                    return True
                finally:
                    kernel32.CloseHandle(process)
            return False
        else:
            try:
                os.kill(pid, 0)
                return True
            except OSError:
                return False
