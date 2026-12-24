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


def test_restore_edge_cases_and_dry_run(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("hello")
    dst = tmp_path / "dst"
    job = _make_job(tmp_path, [src], dst, mode="zip")

    # No snapshots available
    with pytest.raises(RestoreError, match="No snapshots"):
        restore_job(job, RestoreOptions(to_dir=tmp_path / "out"), _quiet_console())

    match = collect_files(job.sources, [])
    create_zip_backup(job, match.files, match.source_metas, _quiet_console(), now=datetime(2026, 12, 24, 9, 0, 0))
    create_zip_backup(job, match.files, match.source_metas, _quiet_console(), now=datetime(2026, 12, 24, 10, 0, 0))

    # Select by index, substring, and missing selector
    from backup_tool.restorer import select_snapshot

    snaps = list_job_snapshots(job)
    assert select_snapshot(snaps, "1").name.endswith("10-00-00.zip")
    assert select_snapshot(snaps, "09-00-00").name.endswith("09-00-00.zip")
    with pytest.raises(RestoreError):
        select_snapshot(snaps, "99")
    with pytest.raises(RestoreError):
        select_snapshot(snaps, "no-such-snap")

    # Dry-run restore writes nothing
    out_dir = tmp_path / "dry_out"
    res = restore_job(job, RestoreOptions(to_dir=out_dir, dry_run=True), _quiet_console())
    assert res.restored == 1
    assert not out_dir.exists()

    # Copy-mode restore with --to
    copy_dst = tmp_path / "copy_dst"
    copy_job = _make_job(tmp_path, [src], copy_dst, mode="copy")
    create_copy_backup(copy_job, match.files, _quiet_console())
    copy_out = tmp_path / "copy_out"
    res_c = restore_job(copy_job, RestoreOptions(to_dir=copy_out), _quiet_console())
    assert res_c.restored == 1
    assert (copy_out / "a.txt").read_text() == "hello"

    # Both --to and --in-place rejected
    with pytest.raises(RestoreError, match="not both"):
        restore_job(copy_job, RestoreOptions(to_dir=copy_out, in_place=True), _quiet_console())

    # Non-timestamped zip & mirror listing
    plain_dst = tmp_path / "plain_dst"
    plain_dst.mkdir()
    plain_zip = plain_dst / "docs.zip"
    with zipfile.ZipFile(plain_zip, "w") as zf:
        zf.writestr("docs/hello.txt", "plain")
    plain_job = _make_job(tmp_path, [src], plain_dst, mode="zip")
    plain_job.timestamp = False
    snaps_plain = list_job_snapshots(plain_job)
    assert [s.name for s in snaps_plain] == ["docs.zip"]
    assert [e.rel_posix for e in list_snapshot_files(plain_job, snaps_plain[0])] == ["hello.txt"]

    mirror_dst = tmp_path / "mirror_dst"
    mirror_dst.mkdir()
    (mirror_dst / "item.txt").write_text("m")
    mirror_job = _make_job(tmp_path, [src], mirror_dst, mode="mirror")
    mirror_job.timestamp = False
    snaps_mir = list_job_snapshots(mirror_job)
    assert len(snaps_mir) == 1
    assert snaps_mir[0].kind == "dir"
    assert [e.rel_posix for e in list_snapshot_files(mirror_job, snaps_mir[0])] == ["item.txt"]

    # Ambiguous selector and unsafe paths
    from backup_tool.restorer import _validate_safe_rel_path, select_snapshot

    with pytest.raises(RestoreError, match="ambiguous"):
        select_snapshot(snaps, "docs_")
    with pytest.raises(RestoreError, match="absolute"):
        _validate_safe_rel_path("/etc/passwd")
    with pytest.raises(RestoreError, match="drive-qualified"):
        _validate_safe_rel_path("C:/Windows/win.ini")

    # _resolve_in_place_target: single file, single dir, and unmapped multi-source
    from backup_tool.matcher import SourceMeta
    from backup_tool.restorer import _parse_zip_metadata, _resolve_in_place_target

    f_target, f_root = _resolve_in_place_target("settings.json", [SourceMeta(path=str(tmp_path / "settings.json"), kind="file", prefix="")])
    assert f_target == tmp_path / "settings.json"
    assert f_root == tmp_path

    d_target, d_root = _resolve_in_place_target("sub/a.txt", [SourceMeta(path=str(src), kind="dir", prefix="")])
    assert d_target == src / "sub" / "a.txt"
    assert d_root == src

    with pytest.raises(RestoreError, match="Cannot map"):
        _resolve_in_place_target(
            "unknown/file.txt",
            [
                SourceMeta(path=str(tmp_path / "f1.txt"), kind="file", prefix="f1.txt"),
                SourceMeta(path=str(src), kind="dir", prefix="src"),
            ],
        )

    # Corrupt zip metadata comment is ignored cleanly
    bad_meta_zip = tmp_path / "bad_meta.zip"
    with zipfile.ZipFile(bad_meta_zip, "w") as zf:
        zf.comment = b"{not json"
        zf.writestr("docs/x.txt", "x")
    with zipfile.ZipFile(bad_meta_zip, "r") as zf:
        assert _parse_zip_metadata(zf) == {}

    # Timestamped zip mode also picks up plain <job>.zip
    ts_dst = tmp_path / "ts_dst"
    ts_dst.mkdir()
    with zipfile.ZipFile(ts_dst / "docs.zip", "w") as zf:
        zf.writestr("docs/a.txt", "a")
    ts_job = _make_job(tmp_path, [src], ts_dst, mode="zip")
    ts_job.timestamp = True
    assert [s.name for s in list_job_snapshots(ts_job)] == ["docs.zip"]

    # Non-existent zip dir returns empty snapshots
    assert list_job_snapshots(_make_job(tmp_path, [src], tmp_path / "no_such_dir")) == []

    # Exact snapshot selector & missing plain zip & empty mirror dir
    assert select_snapshot(snaps, snaps[0].name) == snaps[0]
    empty_plain = tmp_path / "empty_plain"
    empty_plain.mkdir()
    ep_job = _make_job(tmp_path, [src], empty_plain, mode="zip")
    ep_job.timestamp = False
    assert list_job_snapshots(ep_job) == []
    em_job = _make_job(tmp_path, [src], empty_plain, mode="mirror")
    em_job.timestamp = False
    assert list_job_snapshots(em_job) == []

    # Non-fatal OSError during copy restore increments failed count
    from unittest.mock import patch

    copy_out2 = tmp_path / "copy_out2"
    with patch("backup_tool.restorer.shutil.copy2", side_effect=OSError("io err")):
        res_fail = restore_job(copy_job, RestoreOptions(to_dir=copy_out2), _quiet_console())
    assert res_fail.failed == 1
