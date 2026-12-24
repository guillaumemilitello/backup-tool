from __future__ import annotations

from datetime import datetime
import io
import json
from pathlib import Path
import zipfile

import pytest

from backup_tool.archiver import (
    DestinationNotWritableError,
    MIRROR_MARKER_NAME,
    MirrorSafetyError,
    check_dst_writable,
    create_copy_backup,
    create_mirror_backup,
    create_zip_backup,
)
from backup_tool.config import JobConfig
from backup_tool.console import Console
from backup_tool.matcher import collect_files


def _make_job(
    tmp_path: Path,
    src: Path,
    dst: Path,
    mode: str = "zip",
    wrap_root: bool = True,
    on_locked: str = "warn",
    timestamp: bool = True,
) -> JobConfig:
    return JobConfig(
        name="docs",
        sources=[src],
        dst=dst,
        mode=mode,
        timestamp=timestamp,
        timestamp_format="%Y-%m-%d_%H-%M-%S",
        compression_level=6,
        wrap_root=wrap_root,
        keep_last=10,
        max_age_days=30,
        skip_if_unchanged=True,
        change_detection="mtime",
        on_locked=on_locked,
        follow_symlinks=False,
        staging_dir=tmp_path / "staging",
        ignore=[],
    )


def _quiet_console() -> Console:
    return Console(stream=io.StringIO(), quiet=True, force_tty=False)


def test_zip_backup_metadata_and_collision_suffix(tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "a.txt").write_text("hello world" * 100)
    (src / "sub" / "b.txt").write_text("nested content")
    dst = tmp_path / "dst"
    job = _make_job(tmp_path, src, dst, mode="zip", wrap_root=True)
    match = collect_files(job.sources, [])

    fixed_now = datetime(2026, 12, 24, 10, 0, 0)
    r1 = create_zip_backup(job, match.files, match.source_metas, _quiet_console(), now=fixed_now)
    r2 = create_zip_backup(job, match.files, match.source_metas, _quiet_console(), now=fixed_now)

    assert r1.artifact_path.name == "docs_2026-12-24_10-00-00.zip"
    assert r2.artifact_path.name == "docs_2026-12-24_10-00-00_1.zip"
    assert not list(job.staging_dir.glob("*.tmp"))

    with zipfile.ZipFile(r1.artifact_path, "r") as zf:
        assert zf.testzip() is None
        names = sorted(zf.namelist())
        assert names == ["docs/a.txt", "docs/sub/b.txt"]
        meta = json.loads(zf.comment.decode("utf-8"))
        assert meta["tool"] == "backup_tool"
        assert meta["wrap_root"] is True
        assert meta["job"] == "docs"


def test_copy_backup_mode(tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "hello.txt").write_text("hi")
    (src / "sub" / "nested.txt").write_text("yo")
    dst = tmp_path / "dst"
    job = _make_job(tmp_path, src, dst, mode="copy", timestamp=True)
    match = collect_files(job.sources, [])

    res = create_copy_backup(job, match.files, _quiet_console(), now=datetime(2026, 12, 24, 12, 0, 0))
    assert (res.artifact_path / "hello.txt").read_text() == "hi"
    assert (res.artifact_path / "sub" / "nested.txt").read_text() == "yo"


def test_mirror_safety_refuses_unmanaged_non_empty_dir(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("new")
    dst = tmp_path / "dst"
    dst.mkdir()
    (dst / "unrelated.txt").write_text("do not delete me")

    job = _make_job(tmp_path, src, dst, mode="mirror", timestamp=False)
    match = collect_files(job.sources, [])

    with pytest.raises(MirrorSafetyError):
        create_mirror_backup(job, match.files, _quiet_console(), force=False)
    assert (dst / "unrelated.txt").exists()


def test_mirror_syncs_and_prunes_stale_files(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "keep.txt").write_text("v1")
    (src / "old.txt").write_text("bye")
    dst = tmp_path / "dst"

    job = _make_job(tmp_path, src, dst, mode="mirror", timestamp=False)
    m1 = collect_files(job.sources, [])
    r1 = create_mirror_backup(job, m1.files, _quiet_console())
    assert r1.files_written == 2
    assert (dst / MIRROR_MARKER_NAME).is_file()
    assert (dst / "old.txt").is_file()

    (src / "old.txt").unlink()
    m2 = collect_files(job.sources, [])
    r2 = create_mirror_backup(job, m2.files, _quiet_console())
    assert r2.files_written == 0
    assert r2.removed_files == 1
    assert not (dst / "old.txt").exists()
    assert (dst / "keep.txt").read_text() == "v1"


def test_check_dst_writable_fails_when_file_blocks_or_permission_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x")
    with pytest.raises(DestinationNotWritableError):
        check_dst_writable(blocker / "child")

    good_dir = tmp_path / "ro_dir"
    good_dir.mkdir()
    orig_open = Path.open

    def deny_probe(self: Path, *args, **kwargs):
        if self.name.startswith("~$backup_write_test_"):
            raise PermissionError(13, "Access denied", str(self))
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_probe)
    with pytest.raises(DestinationNotWritableError, match="Cannot write"):
        check_dst_writable(good_dir)


def test_zip_locked_file_warn_vs_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "src"
    src.mkdir()
    good = src / "good.txt"
    locked = src / "locked.docx"
    good.write_text("ok")
    locked.write_text("secret")
    dst = tmp_path / "dst"

    orig_open = Path.open

    def block_locked(self: Path, *args, **kwargs):
        if self == locked and args and args[0] == "rb":
            raise PermissionError(13, "Sharing violation", str(self))
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", block_locked)

    job_warn = _make_job(tmp_path, src, dst, mode="zip", on_locked="warn")
    match = collect_files(job_warn.sources, [])
    res = create_zip_backup(job_warn, match.files, match.source_metas, _quiet_console())
    assert res.partial is True
    assert res.locked_files == ["locked.docx"]
    assert res.files_written == 1

    job_fail = _make_job(tmp_path, src, dst, mode="zip", on_locked="fail")
    with pytest.raises(PermissionError):
        create_zip_backup(job_fail, match.files, match.source_metas, _quiet_console())


def test_archiver_cross_drive_finalize_and_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from backup_tool import archiver

    staged = tmp_path / "stage.zip.tmp"
    staged.write_bytes(b"payload")
    final = tmp_path / "out" / "final.zip"

    # Cross-drive path copies to ~$*.tmp then replaces
    monkeypatch.setattr(archiver, "_same_drive", lambda a, b: False)
    archiver.finalize_staged_file(staged, final)
    assert final.read_bytes() == b"payload"
    assert not staged.exists()

    # Cross-drive failure cleans up temporary files
    staged2 = tmp_path / "stage2.zip.tmp"
    staged2.write_bytes(b"x")
    with monkeypatch.context() as m:
        m.setattr(archiver, "_replace_with_retry", lambda s, d: (_ for _ in ()).throw(PermissionError("locked")))
        with pytest.raises(PermissionError):
            archiver.finalize_staged_file(staged2, tmp_path / "out" / "final2.zip")
    assert not staged2.exists()

    # Retry succeeds on second attempt
    calls = {"n": 0}
    orig_replace = archiver.os.replace

    def flaky_replace(src_p, dst_p):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError("busy")
        return orig_replace(src_p, dst_p)

    monkeypatch.setattr(archiver.os, "replace", flaky_replace)
    monkeypatch.setattr(archiver.time, "sleep", lambda _: None)
    s3 = tmp_path / "s3.tmp"
    s3.write_bytes(b"ok")
    f3 = tmp_path / "f3.zip"
    archiver._replace_with_retry(s3, f3, retries=3)
    assert f3.read_bytes() == b"ok"


def test_archiver_copy_and_mirror_edge_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from backup_tool import archiver

    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    good = src / "good.txt"
    locked = src / "sub" / "locked.txt"
    good.write_text("ok")
    locked.write_text("busy")

    # Copy without timestamp + locked warn
    orig_copy2 = archiver.shutil.copy2

    def block_locked(s, d, *args, **kwargs):
        if Path(s) == locked:
            raise PermissionError(13, "Sharing violation", str(s))
        return orig_copy2(s, d, *args, **kwargs)

    monkeypatch.setattr(archiver.shutil, "copy2", block_locked)
    copy_dst = tmp_path / "copy_dst"
    job_copy = _make_job(tmp_path, src, copy_dst, mode="copy", timestamp=False, on_locked="warn")
    match = collect_files(job_copy.sources, [])
    res_copy = create_copy_backup(job_copy, match.files, _quiet_console())
    assert res_copy.partial is True
    assert res_copy.locked_files == ["sub/locked.txt"]
    assert res_copy.artifact_path == copy_dst

    # Mirror with locked file skips stale cleanup
    mirror_dst = tmp_path / "mirror_dst"
    mirror_dst.mkdir()
    stale = mirror_dst / "stale.txt"
    stale.write_text("keep during partial")
    job_mirror = _make_job(tmp_path, src, mirror_dst, mode="mirror", timestamp=False, on_locked="warn")
    res_mirror = create_mirror_backup(job_mirror, match.files, _quiet_console(), force=True)
    assert res_mirror.partial is True
    assert stale.exists()

    # Corrupt mirror marker fails without force
    (mirror_dst / MIRROR_MARKER_NAME).write_text("{bad json")
    with pytest.raises(MirrorSafetyError):
        create_mirror_backup(job_mirror, match.files, _quiet_console(), force=False)

    # Zip comment overflow fallback + DOS timestamp clamping
    long_job = _make_job(tmp_path, src, tmp_path / "dst2", mode="zip")
    from backup_tool.matcher import SourceMeta

    huge_metas = [SourceMeta(kind="file", prefix=f"f{i}", path="x" * 1000) for i in range(80)]
    comment = archiver._build_zip_comment(long_job, huge_metas, "2026-01-01T00:00:00")
    assert b"sources" not in comment

    # Mirror empty dir removal
    empty_sub = mirror_dst / "empty_dir"
    empty_sub.mkdir()
    archiver._remove_empty_dirs(mirror_dst, mirror_dst)
    assert not empty_sub.exists()

    # _is_locked_error winerror handling
    win_err = OSError("sharing violation")
    win_err.winerror = 32  # type: ignore[attr-defined]
    assert archiver._is_locked_error(win_err) is True
    assert archiver._is_locked_error(OSError("other")) is False

    # _make_zip_info clamps out-of-range DOS years
    import os
    from backup_tool.matcher import MatchedFile

    old_f = tmp_path / "old.txt"
    old_f.write_text("old")
    os.utime(old_f, (0, 0))  # 1970
    info_old = archiver._make_zip_info(
        MatchedFile(abs_path=old_f, rel_posix="old.txt", size=3, mtime_ns=0),
        "old.txt",
    )
    assert info_old.date_time[0] == 1980

    # unique_snapshot_path skips multiple collisions
    col_dir = tmp_path / "col"
    col_dir.mkdir()
    (col_dir / "snap.zip").write_bytes(b"0")
    (col_dir / "snap_1.zip").write_bytes(b"1")
    assert archiver.unique_snapshot_path(col_dir, "snap", ".zip").name == "snap_2.zip"

    # check_dst_writable raises for non-existent drive/root
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Path, "exists", lambda self: False)
        with pytest.raises(DestinationNotWritableError):
            archiver.check_dst_writable(tmp_path / "missing")

    # _replace_with_retry exhausts retries and raises last PermissionError
    monkeypatch.setattr(archiver.time, "sleep", lambda _: None)
    with monkeypatch.context() as mp:
        mp.setattr(archiver.os, "replace", lambda s, d: (_ for _ in ()).throw(PermissionError("locked")))
        with pytest.raises(PermissionError, match="locked"):
            archiver._replace_with_retry(col_dir / "snap.zip", col_dir / "snap_1.zip", retries=2)

    # Low free disk space warning in zip mode
    monkeypatch.setattr(archiver.shutil, "disk_usage", lambda p: type("U", (), {"free": 0})())
    job_low = _make_job(tmp_path, src, tmp_path / "dst_low", mode="zip")
    match_low = collect_files(job_low.sources, [])
    create_zip_backup(job_low, match_low.files, match_low.source_metas, _quiet_console())

    # Copy & mirror on_locked='fail' propagate PermissionError
    job_cf = _make_job(tmp_path, src, tmp_path / "dst_cf", mode="copy", on_locked="fail")
    monkeypatch.setattr(archiver.shutil, "copy2", lambda s, d: (_ for _ in ()).throw(PermissionError("locked")))
    with pytest.raises(PermissionError):
        create_copy_backup(job_cf, match_low.files, _quiet_console())
    job_mf = _make_job(tmp_path, src, tmp_path / "dst_mf", mode="mirror", on_locked="fail")
    with pytest.raises(PermissionError):
        create_mirror_backup(job_mf, match_low.files, _quiet_console())


def test_snapshot_manifests_written_for_zip_copy_and_mirror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backup_tool.manifest import SNAPSHOT_MANIFEST_NAME

    src = tmp_path / "src"
    src.mkdir()
    good = src / "good.txt"
    locked = src / "locked.txt"
    good.write_text("ok", encoding="utf-8")
    locked.write_text("busy", encoding="utf-8")

    # Partial zip records partial=True and files_written=1 in comment
    orig_open = Path.open

    def block_locked(self: Path, *args, **kwargs):
        if self == locked and args and args[0] == "rb":
            raise PermissionError(13, "Sharing violation", str(self))
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", block_locked)
    zip_job = _make_job(tmp_path, src, tmp_path / "zip_dst", mode="zip", on_locked="warn")
    match = collect_files(zip_job.sources, [])
    zip_res = create_zip_backup(
        zip_job,
        match.files,
        match.source_metas,
        _quiet_console(),
        now=datetime(2026, 12, 24, 14, 0, 0),
        config_version=2,
    )
    assert zip_res.partial is True
    with zipfile.ZipFile(zip_res.artifact_path, "r") as zf:
        zmeta = json.loads(zf.comment.decode("utf-8"))
        assert zmeta["schema_version"] == 1
        assert zmeta["min_schema_version"] == 1
        assert zmeta["config_version"] == 2
        assert zmeta["mode"] == "zip"
        assert zmeta["partial"] is True
        assert zmeta["files_written"] == 1
    monkeypatch.undo()

    # Copy writes .backup_manifest.json with sources
    copy_job = _make_job(tmp_path, src, tmp_path / "copy_dst", mode="copy", timestamp=True)
    copy_res = create_copy_backup(
        copy_job,
        match.files,
        _quiet_console(),
        now=datetime(2026, 12, 24, 14, 0, 0),
        source_metas=match.source_metas,
    )
    cmeta = json.loads((copy_res.artifact_path / SNAPSHOT_MANIFEST_NAME).read_text(encoding="utf-8"))
    assert cmeta["tool"] == "backup_tool"
    assert cmeta["mode"] == "copy"
    assert cmeta["job"] == "docs"
    assert cmeta["files_written"] == 2
    assert cmeta["partial"] is False
    assert cmeta["sources"][0]["path"] == str(src)

    # Mirror writes .backup_manifest.json and never prunes it on subsequent sync
    mirror_job = _make_job(tmp_path, src, tmp_path / "mirror_dst", mode="mirror", timestamp=False)
    create_mirror_backup(mirror_job, match.files, _quiet_console(), source_metas=match.source_metas)
    manifest_file = mirror_job.dst / SNAPSHOT_MANIFEST_NAME
    marker_file = mirror_job.dst / MIRROR_MARKER_NAME
    assert manifest_file.is_file()
    assert marker_file.is_file()

    locked.unlink()
    m2 = collect_files(mirror_job.sources, [])
    r2 = create_mirror_backup(mirror_job, m2.files, _quiet_console(), source_metas=m2.source_metas)
    assert r2.removed_files == 1
    assert manifest_file.is_file()
    assert marker_file.is_file()
    mmeta = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert mmeta["mode"] == "mirror"
    assert mmeta["partial"] is False
