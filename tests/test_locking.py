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
