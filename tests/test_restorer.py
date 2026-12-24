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

    # Flip a byte inside the compressed payload to break CRC (skip local header + extra field)
    import struct

    with zipfile.ZipFile(res.artifact_path, "r") as zf:
        info = zf.infolist()[0]
    data = bytearray(res.artifact_path.read_bytes())
    fname_len, extra_len = struct.unpack_from("<HH", data, info.header_offset + 26)
    payload_offset = info.header_offset + 30 + fname_len + extra_len
    data[payload_offset] ^= 0xFF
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


def test_copy_and_mirror_in_place_restore_from_snapshot_manifest(tmp_path: Path) -> None:
    from backup_tool.archiver import create_mirror_backup
    from backup_tool.manifest import SNAPSHOT_MANIFEST_NAME

    f1 = tmp_path / "settings.json"
    f1.write_text('{"v":1}', encoding="utf-8")
    d1 = tmp_path / "profiles"
    d1.mkdir()
    (d1 / "u.ini").write_text("user=bob", encoding="utf-8")

    # Copy multi-source snapshot
    copy_job = _make_job(tmp_path, [f1, d1], tmp_path / "copy_dst", mode="copy")
    match = collect_files(copy_job.sources, [])
    c_res = create_copy_backup(copy_job, match.files, _quiet_console(), source_metas=match.source_metas)
    assert (c_res.artifact_path / SNAPSHOT_MANIFEST_NAME).is_file()

    # Delete originals and restore --in-place WITHOUT relying on job.sources
    f1.unlink()
    (d1 / "u.ini").unlink()
    empty_sources_job = _make_job(tmp_path, [], copy_job.dst, mode="copy")
    r_copy = restore_job(empty_sources_job, RestoreOptions(in_place=True), _quiet_console())
    assert r_copy.restored == 2
    assert f1.read_text(encoding="utf-8") == '{"v":1}'
    assert (d1 / "u.ini").read_text(encoding="utf-8") == "user=bob"
    assert not (d1 / SNAPSHOT_MANIFEST_NAME).exists()

    # Mirror snapshot
    mirror_job = _make_job(tmp_path, [f1, d1], tmp_path / "mirror_dst", mode="mirror")
    mirror_job.timestamp = False
    create_mirror_backup(mirror_job, match.files, _quiet_console(), source_metas=match.source_metas)
    f1.unlink()
    (d1 / "u.ini").unlink()
    empty_mirror_job = _make_job(tmp_path, [], mirror_job.dst, mode="mirror")
    empty_mirror_job.timestamp = False
    r_mir = restore_job(empty_mirror_job, RestoreOptions(in_place=True), _quiet_console())
    assert r_mir.restored == 2
    assert not (d1 / SNAPSHOT_MANIFEST_NAME).exists()


def test_standalone_from_all_5_levels_and_relocation(tmp_path: Path) -> None:
    import json
    import shutil
    from backup_tool.config import load_config
    from backup_tool.manifest import ROOT_MANIFEST_NAME
    from backup_tool.restorer import resolve_standalone_source, restore_snapshot
    from backup_tool.runner import run_backups

    src = tmp_path / "src"
    src.mkdir()
    doc = src / "doc.txt"
    doc.write_text("v1", encoding="utf-8")
    # Include a user backup.toml inside the backed-up repo to test false-positive guard
    (src / "backup.toml").write_text("[defaults]\ndestination_root='X:\\\\No'\n[[jobs]]\nname='x'\nsrc='a'\ndst='b'\n", encoding="utf-8")

    root1 = tmp_path / "backups_orig"
    root1.mkdir()
    cfg_path = tmp_path / "backup.toml"
    cfg_path.write_text(
        f"""
config_version = 1
[defaults]
destination_root = {str(root1)!r}
staging_dir = {str(tmp_path / 'staging')!r}

[[jobs]]
name = "docs"
src = {str(src)!r}
dst = "personal/docs"

[[jobs]]
name = "docs-copy"
src = {str(src)!r}
dst = "personal/docs-copy"
mode = "copy"
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    run_backups(cfg, _quiet_console(), force=True)
    doc.write_text("v2", encoding="utf-8")
    run_backups(cfg, _quiet_console(), force=True)

    # Move entire backup root to a brand-new location
    root2 = tmp_path / "backups_moved"
    shutil.move(str(root1), str(root2))

    # Level 1: single zip file
    zips = sorted((root2 / "personal" / "docs").glob("docs_*.zip"))
    assert len(zips) == 2
    s_zip = resolve_standalone_source(zips[0], job_name="wrong_name")
    assert s_zip.kind == "zip"
    assert s_zip.warnings  # mismatch warning
    out1 = tmp_path / "out_zip"
    restore_snapshot(s_zip.job, s_zip.snapshots[0], RestoreOptions(to_dir=out1), _quiet_console())
    assert (out1 / "doc.txt").read_text(encoding="utf-8") == "v1"

    # Level 2: backup root (list jobs, then restore specific older snapshot)
    s_root_list = resolve_standalone_source(root2)
    assert s_root_list.kind == "backup_root"
    assert {j["name"] for j in s_root_list.root_jobs} == {"docs", "docs-copy"}

    s_root_job = resolve_standalone_source(root2, job_name="docs")
    assert s_root_job.kind == "backup_root"
    assert len(s_root_job.snapshots) == 2
    out2 = tmp_path / "out_root_old"
    restore_snapshot(
        s_root_job.job, s_root_job.snapshots[1], RestoreOptions(to_dir=out2), _quiet_console()
    )
    assert (out2 / "doc.txt").read_text(encoding="utf-8") == "v1"

    # Level 3: single copy snapshot containing user's backup.toml must NOT be treated as backup_root
    copy_snaps = sorted((root2 / "personal" / "docs-copy").iterdir())
    assert len(copy_snaps) == 2
    s_snap_dir = resolve_standalone_source(copy_snaps[0])
    assert s_snap_dir.kind == "snapshot_dir"
    assert s_snap_dir.job.name == "docs-copy"

    # Level 4: job multi-snapshot folder (both zip and copy)
    s_job_zip = resolve_standalone_source(root2 / "personal" / "docs")
    assert s_job_zip.kind == "job_dir"
    assert len(s_job_zip.snapshots) == 2
    s_job_copy = resolve_standalone_source(root2 / "personal" / "docs-copy")
    assert s_job_copy.kind == "job_dir"
    assert len(s_job_copy.snapshots) == 2

    # Level 5: backup root missing backup_manifest.json falls back to backup.toml
    (root2 / ROOT_MANIFEST_NAME).unlink()
    s_toml_root = resolve_standalone_source(root2, job_name="docs")
    assert s_toml_root.kind == "backup_root"
    assert len(s_toml_root.snapshots) == 2

    # Level 6: plain directory snapshot without any manifest
    plain_dir = tmp_path / "legacy_plain"
    plain_dir.mkdir()
    (plain_dir / "old.txt").write_text("legacy", encoding="utf-8")
    s_plain = resolve_standalone_source(plain_dir)
    assert s_plain.kind == "snapshot_dir"
    out_plain = tmp_path / "out_plain"
    restore_snapshot(s_plain.job, s_plain.snapshots[0], RestoreOptions(to_dir=out_plain), _quiet_console())
    assert (out_plain / "old.txt").read_text(encoding="utf-8") == "legacy"

    # Security: tampered root manifest path traversal rejected
    (root2 / ROOT_MANIFEST_NAME).write_text(
        json.dumps(
            {
                "tool": "backup_tool",
                "schema_version": 1,
                "jobs": {"evil": {"name": "evil", "mode": "zip", "dst_rel": "../../outside", "snapshots": []}},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RestoreError, match="traversal|escapes"):
        resolve_standalone_source(root2, job_name="evil")


def test_manifest_schema_gates_and_source_validation(tmp_path: Path) -> None:
    import json
    from backup_tool.manifest import (
        SNAPSHOT_MANIFEST_NAME,
        parse_source_metas,
        rel_posix_under,
        safe_resolve_under,
    )
    from backup_tool.restorer import resolve_standalone_source

    # Incompatible min_schema_version in zip comment rejected
    future_zip = tmp_path / "future.zip"
    with zipfile.ZipFile(future_zip, "w") as zf:
        zf.comment = json.dumps(
            {"tool": "backup_tool", "schema_version": 99, "min_schema_version": 99}
        ).encode("utf-8")
        zf.writestr("a.txt", "hi")
    with pytest.raises(RestoreError, match="Upgrade backup_tool"):
        resolve_standalone_source(future_zip)

    # Additive newer schema_version in .backup_manifest.json warns cleanly
    snap_dir = tmp_path / "snap_v2"
    snap_dir.mkdir()
    (snap_dir / "a.txt").write_text("hi", encoding="utf-8")
    (snap_dir / SNAPSHOT_MANIFEST_NAME).write_text(
        json.dumps(
            {
                "tool": "backup_tool",
                "schema_version": 2,
                "min_schema_version": 1,
                "job": "j",
                "mode": "copy",
                "sources": [],
            }
        ),
        encoding="utf-8",
    )
    src_v2 = resolve_standalone_source(snap_dir)
    assert any("newer manifest schema version 2" in w for w in src_v2.warnings)

    # Malformed source entries filtered out safely
    valid = parse_source_metas(
        [
            {"path": "C:/ok", "kind": "dir", "prefix": "ok"},
            {"path": "C:/bad", "kind": "symlink", "prefix": "bad"},
            {"path": "C:/bad2", "kind": "dir", "prefix": "../evil"},
            {"path": "", "kind": "file", "prefix": ""},
        ]
    )
    assert len(valid) == 1
    assert valid[0].prefix == "ok"

    # rel_posix_under & safe_resolve_under edge cases
    assert rel_posix_under(tmp_path, tmp_path) == "."
    assert rel_posix_under(tmp_path.parent, tmp_path) is None
    assert safe_resolve_under(tmp_path, ".") == tmp_path.resolve()
    with pytest.raises(ValueError, match="absolute"):
        safe_resolve_under(tmp_path, "/etc/passwd")
    with pytest.raises(ValueError, match="drive-qualified"):
        safe_resolve_under(tmp_path, "C:/Windows")
    with pytest.raises(ValueError, match="traversal"):
        safe_resolve_under(tmp_path, "../escape")
