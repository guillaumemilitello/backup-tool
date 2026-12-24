from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from backup_tool.locking import BackupLockedError, RunLock, _is_pid_alive


def test_is_pid_alive() -> None:
    assert _is_pid_alive(0) is False
    assert _is_pid_alive(-5) is False
    assert _is_pid_alive(os.getpid()) is True


def test_run_lock_acquire_and_release(tmp_path: Path) -> None:
    lock_path = tmp_path / ".backup_tool.lock"
    with RunLock(lock_path):
        assert lock_path.is_file()
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        assert data["pid"] == os.getpid()
    assert not lock_path.exists()


def test_run_lock_conflict_and_stale_recovery(tmp_path: Path) -> None:
    lock_path = tmp_path / ".backup_tool.lock"
    lock_path.write_text(json.dumps({"pid": os.getpid(), "started_at": "now"}), encoding="utf-8")

    with pytest.raises(BackupLockedError, match="already running"):
        with RunLock(lock_path):
            pass

    # Stale lockfile (dead PID) should be recovered automatically
    lock_path.write_text(json.dumps({"pid": 999999}), encoding="utf-8")
    with patch("backup_tool.locking._is_pid_alive", return_value=False):
        with RunLock(lock_path):
            assert lock_path.is_file()
    assert not lock_path.exists()

    # Corrupt lockfile should also be recovered
    lock_path.write_text("{corrupt", encoding="utf-8")
    with RunLock(lock_path):
        assert lock_path.is_file()
    assert not lock_path.exists()

    # Unremovable stale lockfile raises BackupLockedError
    lock_path.write_text("{corrupt", encoding="utf-8")
    with patch.object(Path, "unlink", side_effect=OSError("denied")):
        with pytest.raises(BackupLockedError, match="Could not remove stale lockfile"):
            with RunLock(lock_path):
                pass
    lock_path.unlink(missing_ok=True)


def test_run_lock_double_release(tmp_path: Path) -> None:
    lock = RunLock(tmp_path / ".lock")
    lock.release()  # no-op before acquire
    lock.acquire()
    lock.release()
    lock.release()  # idempotent


def test_is_pid_alive_posix_branch() -> None:
    from backup_tool import locking

    with (
        patch.object(locking.os, "name", "posix"),
        patch.object(locking.os, "kill", return_value=None),
    ):
        assert _is_pid_alive(1234) is True

    with (
        patch.object(locking.os, "name", "posix"),
        patch.object(locking.os, "kill", side_effect=ProcessLookupError()),
    ):
        assert _is_pid_alive(1234) is False

    with (
        patch.object(locking.os, "name", "posix"),
        patch.object(locking.os, "kill", side_effect=PermissionError()),
    ):
        assert _is_pid_alive(1234) is True

    with (
        patch.object(locking.os, "name", "posix"),
        patch.object(locking.os, "kill", side_effect=OSError()),
    ):
        assert _is_pid_alive(1234) is False


def test_is_pid_alive_win32_branches() -> None:
    import ctypes
    from types import SimpleNamespace
    from backup_tool import locking

    fake_k32 = SimpleNamespace(
        OpenProcess=lambda access, inherit, pid: 0,
        GetLastError=lambda: 5,
        GetExitCodeProcess=lambda h, code_ptr: 1,
        CloseHandle=lambda h: 1,
    )
    with (
        patch.object(locking.os, "name", "nt"),
        patch.object(ctypes, "windll", SimpleNamespace(kernel32=fake_k32), create=True),
    ):
        # Access denied (err == 5) -> alive
        assert _is_pid_alive(1234) is True
        fake_k32.GetLastError = lambda: 87
        assert _is_pid_alive(1234) is False

        # Valid handle with STILL_ACTIVE (259)
        fake_k32.OpenProcess = lambda access, inherit, pid: 42

        def active_exit(h, code_ptr):
            code_ptr._obj.value = 259
            return 1

        fake_k32.GetExitCodeProcess = active_exit
        assert _is_pid_alive(1234) is True

        # GetExitCodeProcess returns 0 -> fallback True
        fake_k32.GetExitCodeProcess = lambda h, code_ptr: 0
        assert _is_pid_alive(1234) is True

        # Exception inside Win32 check -> falls back cleanly
        fake_k32.OpenProcess = lambda *a: (_ for _ in ()).throw(RuntimeError("boom"))
        with patch.object(locking.os, "kill", side_effect=OSError()):
            assert _is_pid_alive(1234) is False
