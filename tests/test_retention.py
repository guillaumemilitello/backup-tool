from __future__ import annotations

from datetime import datetime
from pathlib import Path

from backup_tool.config import JobConfig
from backup_tool.retention import apply_retention, discover_timestamped_snapshots


def _job(tmp_path: Path, dst: Path, mode: str = "zip", keep_last: int = 2, max_age_days: int = 30) -> JobConfig:
    return JobConfig(
        name="docs",
        sources=[tmp_path / "src"],
        dst=dst,
        mode=mode,
        timestamp=True,
        timestamp_format="%Y-%m-%d_%H-%M-%S",
        compression_level=6,
        wrap_root=True,
        keep_last=keep_last,
        max_age_days=max_age_days,
        skip_if_unchanged=True,
        change_detection="mtime",
        on_locked="warn",
        follow_symlinks=False,
        staging_dir=tmp_path / "staging",
        ignore=[],
    )


def test_keep_last_and_unrelated_files_preserved(tmp_path: Path) -> None:
    dst = tmp_path / "dst"
    dst.mkdir()
    names = [
        "docs_2026-12-20_10-00-00.zip",
        "docs_2026-12-21_10-00-00.zip",
        "docs_2026-12-22_10-00-00.zip",
        "docs_2026-12-22_10-00-00_1.zip",
    ]
    for n in names:
        (dst / n).write_bytes(b"zip")
    unrelated = dst / "important_notes.zip"
    unrelated.write_bytes(b"keep")
    other_job = dst / "other_2026-12-01_10-00-00.zip"
    other_job.write_bytes(b"keep")

    job = _job(tmp_path, dst, keep_last=2, max_age_days=0)
    snaps = discover_timestamped_snapshots(job)
    assert [s.name for s in snaps] == [
        "docs_2026-12-22_10-00-00_1.zip",
        "docs_2026-12-22_10-00-00.zip",
        "docs_2026-12-21_10-00-00.zip",
        "docs_2026-12-20_10-00-00.zip",
    ]

    # Dry run does not delete anything
    would = apply_retention(job, dry_run=True)
    assert len(would) == 2
    assert all((dst / n).exists() for n in names)

    deleted = apply_retention(job, dry_run=False)
    assert {d.name for d in deleted} == {
        "docs_2026-12-21_10-00-00.zip",
        "docs_2026-12-20_10-00-00.zip",
    }
    assert unrelated.exists()
    assert other_job.exists()


def test_max_age_always_keeps_at_least_one_snapshot(tmp_path: Path) -> None:
    dst = tmp_path / "dst"
    dst.mkdir()
    old_only = dst / "docs_2020-01-01_00-00-00.zip"
    old_only.write_bytes(b"z")

    job = _job(tmp_path, dst, keep_last=0, max_age_days=7)
    deleted = apply_retention(job, now=datetime(2026, 12, 24, 0, 0, 0))
    assert deleted == []
    assert old_only.exists()

    older = dst / "docs_2019-01-01_00-00-00.zip"
    older.write_bytes(b"z")
    deleted2 = apply_retention(job, now=datetime(2026, 12, 24, 0, 0, 0))
    assert [d.name for d in deleted2] == [older.name]
    assert old_only.exists()


def test_retention_copy_dirs_and_no_op_cases(tmp_path: Path) -> None:
    dst = tmp_path / "dst"
    dst.mkdir()
    d1 = dst / "docs_2026-12-20_10-00-00"
    d2 = dst / "docs_2026-12-21_10-00-00"
    d1.mkdir()
    d2.mkdir()
    (d1 / "a.txt").write_text("old")
    (d2 / "b.txt").write_text("new")
    # File with matching name should be ignored in copy mode
    (dst / "docs_2026-12-19_10-00-00").write_text("not a dir")

    job = _job(tmp_path, dst, mode="copy", keep_last=1, max_age_days=0)
    deleted = apply_retention(job, dry_run=False)
    assert [d.name for d in deleted] == [d1.name]
    assert not d1.exists()
    assert d2.exists()

    # Mirror mode and disabled limits return empty
    mirror_job = _job(tmp_path, dst, mode="mirror", keep_last=1, max_age_days=1)
    assert apply_retention(mirror_job) == []
    unlimited_job = _job(tmp_path, dst, mode="zip", keep_last=0, max_age_days=0)
    assert apply_retention(unlimited_job) == []

    # Invalid date in snapshot name is skipped cleanly, and zip-mode ignores dirs
    bad_ts = dst / "docs_2026-99-99_00-00-00.zip"
    bad_ts.write_bytes(b"bad")
    dir_in_zip = dst / "docs_2026-12-22_10-00-00.zip"
    dir_in_zip.mkdir()
    zip_job = _job(tmp_path, dst, mode="zip", keep_last=1, max_age_days=0)
    assert discover_timestamped_snapshots(zip_job) == []
