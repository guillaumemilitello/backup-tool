from __future__ import annotations

import io
import json
import os
from pathlib import Path
import time

from backup_tool import EXIT_LOCKED, EXIT_OK, EXIT_PARTIAL
from backup_tool.cli import main
from backup_tool.config import load_config
from backup_tool.console import Console
from backup_tool.runner import run_backups


def _write_cfg(tmp_path: Path, src: Path, dst: Path, extra_defaults: str = "") -> Path:
    cfg = tmp_path / "backup.toml"
    cfg.write_text(
        f"""
[defaults]
destination_root = {str(dst)!r}
staging_dir = {str(tmp_path / 'staging')!r}
{extra_defaults}

[[jobs]]
name = "docs"
src = {str(src)!r}
dst = "docs"
""",
        encoding="utf-8",
    )
    return cfg


def test_end_to_end_skip_self_heal_and_force(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    doc = src / "notes.txt"
    doc.write_text("hello")
    dst = tmp_path / "dst"
    dst.mkdir()
    cfg_path = _write_cfg(tmp_path, src, dst)
    cfg = load_config(cfg_path)

    # First run backs up
    r1, code1 = run_backups(cfg, Console(stream=io.StringIO(), force_tty=False))
    assert code1 == EXIT_OK
    assert r1[0].status == "BACKED UP"
    zips = list((dst / "docs").glob("*.zip"))
    assert len(zips) == 1

    # Second run skips unchanged
    r2, code2 = run_backups(cfg, Console(stream=io.StringIO(), force_tty=False))
    assert code2 == EXIT_OK
    assert r2[0].status == "SKIPPED"

    # Deleting the archive triggers self-healing re-backup
    zips[0].unlink()
    r3, code3 = run_backups(cfg, Console(stream=io.StringIO(), force_tty=False))
    assert code3 == EXIT_OK
    assert r3[0].status == "BACKED UP"

    # --force overrides change detection
    r4, code4 = run_backups(cfg, Console(stream=io.StringIO(), force_tty=False), force=True)
    assert code4 == EXIT_OK
    assert r4[0].status == "BACKED UP"


def test_lockfile_blocks_live_pid_and_recovers_stale(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("x")
    dst = tmp_path / "dst"
    dst.mkdir()
    cfg_path = _write_cfg(tmp_path, src, dst)

    # Live lock (current PID)
    lock_file = tmp_path / ".backup_tool.lock"
    lock_file.write_text(json.dumps({"pid": os.getpid(), "started_at": "now"}), encoding="utf-8")
    code = main(["--config", str(cfg_path), "--quiet"])
    assert code == EXIT_LOCKED

    # Stale lock (impossible/dead PID)
    lock_file.write_text(json.dumps({"pid": 9999999, "started_at": "old"}), encoding="utf-8")
    code2 = main(["--config", str(cfg_path), "--quiet"])
    assert code2 == EXIT_OK
    assert not lock_file.exists()


def test_cli_init_list_dry_run_and_restore(tmp_path: Path, capsys) -> None:
    init_cfg = tmp_path / "new_backup.toml"
    assert main(["init", "--config", str(init_cfg)]) == EXIT_OK
    assert init_cfg.is_file()
    # Second init without --force fails safely
    assert main(["init", "--config", str(init_cfg)]) != EXIT_OK

    src = tmp_path / "src"
    src.mkdir()
    (src / "alpha.txt").write_text("alpha")
    dst = tmp_path / "dst"
    dst.mkdir()
    cfg_path = _write_cfg(tmp_path, src, dst)

    assert main(["--config", str(cfg_path), "--list"]) == EXIT_OK
    out_list = capsys.readouterr().out
    assert "docs" in out_list

    assert main(["--config", str(cfg_path), "--dry-run"]) == EXIT_OK
    assert not (dst / "docs").exists()

    assert main(["--config", str(cfg_path)]) == EXIT_OK
    assert main(["restore", "docs", "--config", str(cfg_path), "--list"]) == EXIT_OK
    assert main(["restore", "docs", "--config", str(cfg_path), "--list-files"]) == EXIT_OK
    restore_dir = tmp_path / "restored"
    assert main(["restore", "docs", "--config", str(cfg_path), "--to", str(restore_dir)]) == EXIT_OK
    assert (restore_dir / "alpha.txt").read_text() == "alpha"


def test_partial_exit_code_skips_retention(tmp_path: Path, monkeypatch) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "good.txt").write_text("ok")
    locked = src / "locked.txt"
    locked.write_text("busy")
    dst = tmp_path / "dst"
    job_dst = dst / "docs"
    job_dst.mkdir(parents=True)
    # Seed an older snapshot that must NOT be pruned on a partial run
    old_snap = job_dst / "docs_2025-01-01_00-00-00.zip"
    old_snap.write_bytes(b"old")

    cfg_path = _write_cfg(tmp_path, src, dst, extra_defaults="keep_last = 1\nmax_age_days = 1")
    cfg = load_config(cfg_path)

    orig_open = Path.open

    def deny_locked(self: Path, *args, **kwargs):
        if self == locked and args and args[0] == "rb":
            raise PermissionError(13, "Locked", str(self))
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_locked)
    results, code = run_backups(cfg, Console(stream=io.StringIO(), force_tty=False))
    assert code == EXIT_PARTIAL
    assert results[0].status == "PARTIAL"
    assert old_snap.exists()


def test_hash_change_detection_ignores_mtime_only_touch(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    doc = src / "file.txt"
    doc.write_text("same content")
    dst = tmp_path / "dst"
    dst.mkdir()
    cfg_path = _write_cfg(tmp_path, src, dst, extra_defaults='change_detection = "hash"')
    cfg = load_config(cfg_path)

    _, code1 = run_backups(cfg, Console(stream=io.StringIO(), force_tty=False))
    assert code1 == EXIT_OK

    # Touch mtime without changing content
    future = time.time() + 100
    os.utime(doc, (future, future))
    results2, code2 = run_backups(cfg, Console(stream=io.StringIO(), force_tty=False))
    assert code2 == EXIT_OK
    assert results2[0].status == "SKIPPED"


def test_cli_flags_before_subcommand_are_preserved(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "doc.txt").write_text("hello")
    dst = tmp_path / "dst"
    dst.mkdir()
    cfg_path = _write_cfg(tmp_path, src, dst)

    assert main(["-c", str(cfg_path), "-q", "backup"]) == EXIT_OK
    out_dir = tmp_path / "out"
    assert main(["-c", str(cfg_path), "-q", "restore", "docs", "--to", str(out_dir)]) == EXIT_OK
    assert (out_dir / "doc.txt").read_text() == "hello"
