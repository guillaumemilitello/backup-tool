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
