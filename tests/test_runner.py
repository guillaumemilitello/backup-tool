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


def test_runner_empty_missing_src_and_modes(tmp_path: Path) -> None:
    from backup_tool import EXIT_FAILED

    src = tmp_path / "empty_src"
    src.mkdir()
    dst = tmp_path / "dst"
    dst.mkdir()

    # Empty source -> EMPTY (EXIT_OK)
    cfg_empty = _write_cfg(tmp_path, src, dst)
    r_empty, code_empty = run_backups(load_config(cfg_empty), Console(stream=io.StringIO(), force_tty=False))
    assert code_empty == EXIT_OK
    assert r_empty[0].status == "EMPTY"

    # Missing source -> FAILED (EXIT_FAILED)
    cfg_missing = _write_cfg(tmp_path, tmp_path / "does_not_exist", dst)
    r_miss, code_miss = run_backups(load_config(cfg_missing), Console(stream=io.StringIO(), force_tty=False))
    assert code_miss == EXIT_FAILED
    assert r_miss[0].status == "FAILED"

    # Copy & mirror modes + disabled jobs
    src2 = tmp_path / "src2"
    src2.mkdir()
    (src2 / "f.txt").write_text("hi")
    cfg_copy = _write_cfg(tmp_path, src2, dst, extra_defaults='mode = "copy"')
    r_copy, code_copy = run_backups(load_config(cfg_copy), Console(stream=io.StringIO(), force_tty=False))
    assert code_copy == EXIT_OK
    assert r_copy[0].status == "BACKED UP"

    cfg_mirror = _write_cfg(tmp_path, src2, dst, extra_defaults='mode = "mirror"\ntimestamp = false')
    r_mir, code_mir = run_backups(load_config(cfg_mirror), Console(stream=io.StringIO(), force_tty=False), force=True)
    assert code_mir == EXIT_OK
    assert r_mir[0].status == "BACKED UP"

    # Disabled job -> no enabled jobs warning
    cfg_dis = tmp_path / "disabled.toml"
    cfg_dis.write_text(
        f"""
[defaults]
destination_root = {str(dst)!r}

[[jobs]]
name = "off"
src = {str(src2)!r}
dst = "off"
enabled = false
""",
        encoding="utf-8",
    )
    r_dis, code_dis = run_backups(load_config(cfg_dis), Console(stream=io.StringIO(), force_tty=False))
    assert code_dis == EXIT_OK
    assert r_dis == []

    # Destination not writable -> FAILED
    from unittest.mock import patch
    from backup_tool.archiver import DestinationNotWritableError

    cfg_ro = _write_cfg(tmp_path, src2, dst)
    with patch("backup_tool.runner.check_dst_writable", side_effect=DestinationNotWritableError("denied")):
        r_ro, code_ro = run_backups(load_config(cfg_ro), Console(stream=io.StringIO(), force_tty=False), force=True)
    assert code_ro == EXIT_FAILED
    assert r_ro[0].status == "FAILED"

    # MirrorSafetyError during backup -> FAILED
    from backup_tool.archiver import MirrorSafetyError

    with patch("backup_tool.runner.create_zip_backup", side_effect=MirrorSafetyError("unsafe")):
        r_ms, code_ms = run_backups(load_config(cfg_ro), Console(stream=io.StringIO(), force_tty=False), force=True)
    assert code_ms == EXIT_FAILED
    assert r_ms[0].status == "FAILED"

    # Dry-run with ignored files and retention pruning
    (src2 / "junk.tmp").write_text("tmp")
    cfg_dry = _write_cfg(tmp_path, src2, dst, extra_defaults='ignore = ["*.tmp"]\nkeep_last = 1')
    (dst / "docs").mkdir(exist_ok=True)
    (dst / "docs" / "docs_2025-01-01_00-00-00.zip").write_bytes(b"old")
    (dst / "docs" / "docs_2025-01-02_00-00-00.zip").write_bytes(b"newer")
    r_dry, code_dry = run_backups(load_config(cfg_dry), Console(stream=io.StringIO(), force_tty=False, verbose=True), dry_run=True, force=True)
    assert code_dry == EXIT_OK
    assert r_dry[0].status == "DRY-RUN"


def test_root_manifest_multi_timestamp_merge_zero_churn_and_bootstrap(tmp_path: Path) -> None:
    from backup_tool.manifest import ROOT_CONFIG_COPY_NAME, ROOT_MANIFEST_NAME
    from backup_tool.restorer import resolve_standalone_source

    src1 = tmp_path / "src1"
    src1.mkdir()
    (src1 / "a.txt").write_text("v1", encoding="utf-8")
    src2 = tmp_path / "src2"
    src2.mkdir()
    (src2 / "b.txt").write_text("v1", encoding="utf-8")
    dst = tmp_path / "backups"
    dst.mkdir()

    cfg_path = tmp_path / "backup.toml"
    cfg_path.write_text(
        f"""
config_version = 1
[defaults]
destination_root = {str(dst)!r}
staging_dir = {str(tmp_path / 'staging')!r}
keep_last = 2
max_age_days = 0

[[jobs]]
name = "job1"
src = {str(src1)!r}
dst = "job1"

[[jobs]]
name = "job2"
src = {str(src2)!r}
dst = "job2"
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    manifest_file = dst / ROOT_MANIFEST_NAME
    root_cfg_copy = dst / ROOT_CONFIG_COPY_NAME

    # Dry-run writes nothing to destination_root
    run_backups(cfg, Console(stream=io.StringIO(), force_tty=False), dry_run=True)
    assert not manifest_file.exists()
    assert not root_cfg_copy.exists()

    # Run job1 only, then job2 only -> both preserved in merged manifest
    run_backups(cfg, Console(stream=io.StringIO(), force_tty=False), selected_jobs=["job1"])
    run_backups(cfg, Console(stream=io.StringIO(), force_tty=False), selected_jobs=["job2"])
    m = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert set(m["jobs"].keys()) == {"job1", "job2"}
    assert len(m["jobs"]["job1"]["snapshots"]) == 1
    assert len(m["jobs"]["job2"]["snapshots"]) == 1
    assert root_cfg_copy.is_file()

    # Zero churn: unchanged SKIPPED run does not rewrite manifest or config copy
    m_mtime = manifest_file.stat().st_mtime_ns
    c_mtime = root_cfg_copy.stat().st_mtime_ns
    time.sleep(0.02)
    r_skip, _ = run_backups(cfg, Console(stream=io.StringIO(), force_tty=False))
    assert all(r.status == "SKIPPED" for r in r_skip)
    assert manifest_file.stat().st_mtime_ns == m_mtime
    assert root_cfg_copy.stat().st_mtime_ns == c_mtime

    # Upgrade bootstrap: deleting backup_manifest.json re-creates & backfills on SKIPPED run
    manifest_file.unlink()
    run_backups(cfg, Console(stream=io.StringIO(), force_tty=False))
    assert manifest_file.is_file()
    m_boot = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert len(m_boot["jobs"]["job1"]["snapshots"]) == 1

    # Multiple forced backups + retention pruning + timestamp_format change
    run_backups(cfg, Console(stream=io.StringIO(), force_tty=False), selected_jobs=["job1"], force=True)
    run_backups(cfg, Console(stream=io.StringIO(), force_tty=False), selected_jobs=["job1"], force=True)
    m_multi = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert len(m_multi["jobs"]["job1"]["snapshots"]) == 2  # keep_last = 2 pruned the 1st

    # Change timestamp_format and remove job2 from config:
    # - old job1 snapshots remain discoverable via manifest union
    # - job2 remains preserved in backup_manifest.json
    cfg_path.write_text(
        f"""
config_version = 1
[defaults]
destination_root = {str(dst)!r}
staging_dir = {str(tmp_path / 'staging')!r}
timestamp_format = "%Y%m%d-%H%M%S"
keep_last = 5
max_age_days = 0

[[jobs]]
name = "job1"
src = {str(src1)!r}
dst = "job1"
""",
        encoding="utf-8",
    )
    run_backups(load_config(cfg_path), Console(stream=io.StringIO(), force_tty=False), force=True)
    m_after = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert "job2" in m_after["jobs"]
    assert len(m_after["jobs"]["job1"]["snapshots"]) == 3
    standalone = resolve_standalone_source(dst, job_name="job1")
    assert len(standalone.snapshots) == 3

    # write_root_config = false suppresses writes (use separate config file so cfg_path is preserved)
    no_root_dst = tmp_path / "no_root_backups"
    no_root_dst.mkdir()
    no_root_cfg = tmp_path / "no_root.toml"
    no_root_cfg.write_text(
        f"""
[defaults]
destination_root = {str(no_root_dst)!r}
staging_dir = {str(tmp_path / 'staging')!r}
write_root_config = false

[[jobs]]
name = "docs"
src = {str(src1)!r}
dst = "docs"
""",
        encoding="utf-8",
    )
    run_backups(load_config(no_root_cfg), Console(stream=io.StringIO(), force_tty=False))
    assert not (no_root_dst / ROOT_MANIFEST_NAME).exists()
    assert not (no_root_dst / ROOT_CONFIG_COPY_NAME).exists()

    # Incompatible existing root manifest is NOT clobbered
    manifest_file.write_text(
        json.dumps({"tool": "backup_tool", "schema_version": 99, "min_schema_version": 99, "jobs": {}}),
        encoding="utf-8",
    )
    out_buf = io.StringIO()
    run_backups(load_config(cfg_path), Console(stream=out_buf, force_tty=False), force=True)
    assert "Could not update root backup metadata" in out_buf.getvalue()
    assert json.loads(manifest_file.read_text(encoding="utf-8"))["min_schema_version"] == 99
