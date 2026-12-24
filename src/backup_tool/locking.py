"""Stale-safe PID lockfile preventing overlapping backup runs."""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
from typing import Any


class BackupLockedError(RuntimeError):
    """Raised when another live instance of backup_tool holds the lockfile."""


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            process_query_limited_info = 0x1000
            still_active = 259
            handle = kernel32.OpenProcess(process_query_limited_info, False, pid)
            if not handle:
                # Access denied (error 5) means the process exists under another user/elevation
                err = kernel32.GetLastError()
                return err == 5
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == still_active
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


class RunLock:
    """Atomic PID lockfile context manager with stale-lock recovery."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._acquired = False

    def _read_existing(self) -> dict[str, Any]:
        try:
            with self.lock_path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        for _attempt in range(2):
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                info = self._read_existing()
                pid = info.get("pid")
                if isinstance(pid, int) and _is_pid_alive(pid):
                    started = info.get("started_at", "unknown time")
                    raise BackupLockedError(
                        f"Another backup_tool instance is already running "
                        f"(PID {pid}, started {started}). Lockfile: '{self.lock_path}'"
                    )
                # Stale lockfile from crashed run — remove and retry once
                try:
                    self.lock_path.unlink(missing_ok=True)
                except OSError as exc:
                    raise BackupLockedError(
                        f"Could not remove stale lockfile '{self.lock_path}': {exc}"
                    ) from exc
                continue

            payload = {
                "pid": os.getpid(),
                "started_at": datetime.now().isoformat(timespec="seconds"),
            }
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            self._acquired = True
            return

        raise BackupLockedError(f"Could not acquire lockfile: '{self.lock_path}'")

    def release(self) -> None:
        if not self._acquired:
            return
        try:
            self.lock_path.unlink(missing_ok=True)
        except OSError:
            pass
        self._acquired = False

    def __enter__(self) -> RunLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()
