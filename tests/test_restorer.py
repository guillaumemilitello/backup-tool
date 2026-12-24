from __future__ import annotations

from datetime import datetime
import io
import os
from pathlib import Path
import zipfile

import pytest

from backup_tool.archiver import create_copy_backup, create_zip_backup
from backup_tool.config import JobConfig
from backup_tool.console import Console
from backup_tool.matcher import collect_files
from backup_tool.restorer import (
    RestoreError,
    RestoreOptions,
    list_job_snapshots,
    list_snapshot_files,
    restore_job,
)


def _quiet_console() -> Console:
    return Console(stream=io.StringIO(), quiet=True, force_tty=False)


def _make_job(tmp_path: Path, sources: list[Path], dst: Path, mode: str = "zip") -> JobConfig:
    return JobConfig(
        name="docs",
        sources=sources,
        dst=dst,
        mode=mode,
        timestamp=True,
        timestamp_format="%Y-%m-%d_%H-%M-%S",
        compression_level=6,
        wrap_root=True,
        keep_last=10,
        max_age_days=30,
        skip_if_unchanged=True,
        change_detection="mtime",
        on_locked="warn",
        follow_symlinks=False,
        staging_dir=tmp_path / "staging",
        ignore=[],
    )


def test_partial_restore_and_overwrite_protection(tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / "taxes").mkdir(parents=True)
    (src / "notes").mkdir(parents=True)
    tax_file = src / "taxes" / "2026.pdf"
    tax_file.write_text("tax return")
    os.utime(tax_file, (1700000000, 1700000000))
    (src / "taxes" / "draft.tmp").write_text("draft")
    (src / "notes" / "todo.txt").write_text("buy milk")

    dst = tmp_path / "dst"
    job = _make_job(tmp_path, [src], dst, mode="zip")
    match = collect_files(job.sources, [])
    create_zip_backup(job, match.files, match.source_metas, _quiet_console(), now=datetime(2026, 12, 24, 9, 0, 0))

    snaps = list_job_snapshots(job)
    assert len(snaps) == 1
    entries = list_snapshot_files(job, snaps[0])
    assert [e.rel_posix for e in entries] == ["notes/todo.txt", "taxes/2026.pdf", "taxes/draft.tmp"]

    target = tmp_path / "restored"
    opts = RestoreOptions(includes=["taxes"], excludes=["*.tmp"], to_dir=target)
    res = restore_job(job, opts, _quiet_console())
    assert res.restored == 1
    restored_tax = target / "taxes" / "2026.pdf"
    assert restored_tax.read_text() == "tax return"
    assert abs(restored_tax.stat().st_mtime - 1700000000) <= 2.0
    assert not (target / "notes").exists()
    assert not (target / "taxes" / "draft.tmp").exists()

    # Re-run without --overwrite skips existing file
    restored_tax.write_text("modified locally")
    res2 = restore_job(job, opts, _quiet_console())
    assert res2.skipped == 1
    assert restored_tax.read_text() == "modified locally"

    # Re-run with --overwrite replaces it
    opts.overwrite = True
    res3 = restore_job(job, opts, _quiet_console())
    assert res3.restored == 1
    assert restored_tax.read_text() == "tax return"


def test_restore_in_place_multi_source_and_deleted_file(tmp_path: Path) -> None:
    cfg_file = tmp_path / "settings.json"
    cfg_file.write_text('{"theme":"dark"}')
    prof_dir = tmp_path / "profiles"
    prof_dir.mkdir()
    (prof_dir / "main.ini").write_text("user=alice")
    dst = tmp_path / "dst"

    job = _make_job(tmp_path, [cfg_file, prof_dir], dst, mode="zip")
    match = collect_files(job.sources, [])
    create_zip_backup(job, match.files, match.source_metas, _quiet_console())

    # Delete original single file & folder content
    cfg_file.unlink()
    (prof_dir / "main.ini").unlink()

    res = restore_job(job, RestoreOptions(in_place=True), _quiet_console())
    assert res.restored == 2
    assert cfg_file.read_text() == '{"theme":"dark"}'
    assert (prof_dir / "main.ini").read_text() == "user=alice"


def test_restore_zero_include_matches_raises(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("hi")
    dst = tmp_path / "dst"
    job = _make_job(tmp_path, [src], dst, mode="copy")
    match = collect_files(job.sources, [])
    create_copy_backup(job, match.files, _quiet_console())

    with pytest.raises(RestoreError, match="No files"):
        restore_job(job, RestoreOptions(includes=["nope/*"], to_dir=tmp_path / "out"), _quiet_console())


def test_restore_blocks_zip_slip(tmp_path: Path) -> None:
    dst = tmp_path / "dst"
    dst.mkdir()
    bad_zip = dst / "docs_2026-12-24_10-00-00.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../../evil.txt", "pwned")

    job = _make_job(tmp_path, [tmp_path / "src"], dst, mode="zip")
    with pytest.raises(RestoreError, match="traversal|Zip-slip"):
        restore_job(job, RestoreOptions(to_dir=tmp_path / "out"), _quiet_console())
    assert not (tmp_path / "evil.txt").exists()


def test_restore_crc_verification_catches_corruption(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "hello.txt").write_text("hello world" * 50)
    dst = tmp_path / "dst"
    job = _make_job(tmp_path, [src], dst, mode="zip")
    match = collect_files(job.sources, [])
    res = create_zip_backup(job, match.files, match.source_metas, _quiet_console())

    # Flip a byte inside the compressed payload to break CRC
    data = bytearray(res.artifact_path.read_bytes())
    data[len(data) // 3] ^= 0xFF
    res.artifact_path.write_bytes(bytes(data))

    with pytest.raises(RestoreError, match="CRC|Cannot open"):
        restore_job(job, RestoreOptions(to_dir=tmp_path / "out", verify=True), _quiet_console())
