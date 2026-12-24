"""Snapshot discovery and safe retention pruning."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import os
from pathlib import Path
import re
import shutil

from backup_tool.config import JobConfig

_SNAPSHOT_METADATA_FILENAMES = frozenset({".backup_tool_mirror", ".backup_manifest.json"})

# Map common strftime directives to regex capture fragments
_STRFTIME_REGEX: dict[str, str] = {
    "%Y": r"\d{4}",
    "%y": r"\d{2}",
    "%m": r"\d{2}",
    "%d": r"\d{2}",
    "%H": r"\d{2}",
    "%M": r"\d{2}",
    "%S": r"\d{2}",
    "%j": r"\d{3}",
    "%I": r"\d{2}",
    "%f": r"\d{6}",
    "%%": r"%",
}


@dataclass(slots=True)
class SnapshotInfo:
    name: str
    path: Path
    kind: str  # "zip" | "dir"
    timestamp: datetime
    collision_index: int
    size_bytes: int


def _timestamp_format_to_regex(fmt: str) -> str:
    parts: list[str] = []
    i = 0
    n = len(fmt)
    while i < n:
        if fmt[i] == "%" and i + 1 < n:
            token = fmt[i : i + 2]
            if token in _STRFTIME_REGEX:
                parts.append(_STRFTIME_REGEX[token])
            else:
                parts.append(r"[^/\\]+")
            i += 2
        else:
            parts.append(re.escape(fmt[i]))
            i += 1
    return "".join(parts)


def _compile_snapshot_regex(job: JobConfig) -> re.Pattern[str]:
    ts_re = _timestamp_format_to_regex(job.timestamp_format)
    suffix = r"\.zip" if job.mode == "zip" else ""
    flags = re.IGNORECASE if os.name == "nt" else 0
    pattern = rf"^{re.escape(job.name)}_(?P<ts>{ts_re})(?:_(?P<col>\d+))?{suffix}$"
    return re.compile(pattern, flags)


def parse_collision_index(name: str, job: JobConfig) -> int:
    """Extract the same-second collision suffix (_1, _2, ...) from a snapshot name."""
    if not job.timestamp or job.mode == "mirror":
        return 0
    rx = _compile_snapshot_regex(job)
    m = rx.match(name)
    if not m or not m.group("col"):
        return 0
    return int(m.group("col"))


def _dir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        is_root = Path(root) == path
        for fname in files:
            if is_root and fname in _SNAPSHOT_METADATA_FILENAMES:
                continue
            try:
                total += os.path.getsize(os.path.join(root, fname))
            except OSError:
                pass
    return total


def discover_timestamped_snapshots(job: JobConfig) -> list[SnapshotInfo]:
    """Find timestamped snapshots strictly belonging to this job, sorted newest-first."""
    if not job.dst.is_dir():
        return []
    rx = _compile_snapshot_regex(job)
    snapshots: list[SnapshotInfo] = []
    for entry in job.dst.iterdir():
        if job.mode == "zip" and not entry.is_file():
            continue
        if job.mode != "zip" and not entry.is_dir():
            continue
        m = rx.match(entry.name)
        if not m:
            continue
        ts_str = m.group("ts")
        col = int(m.group("col")) if m.group("col") else 0
        try:
            dt = datetime.strptime(ts_str, job.timestamp_format)
        except ValueError:
            continue
        size = entry.stat().st_size if entry.is_file() else _dir_size(entry)
        snapshots.append(
            SnapshotInfo(
                name=entry.name,
                path=entry,
                kind="zip" if entry.is_file() else "dir",
                timestamp=dt,
                collision_index=col,
                size_bytes=size,
            )
        )
    snapshots.sort(
        key=lambda s: (s.timestamp, s.collision_index, s.path.stat().st_mtime),
        reverse=True,
    )
    return snapshots


def _same_path(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.normpath(str(a))) == os.path.normcase(
        os.path.normpath(str(b))
    )


def plan_retention(
    job: JobConfig,
    keep_path: Path | None = None,
    now: datetime | None = None,
) -> list[SnapshotInfo]:
    """Return snapshots to prune according to keep_last and max_age_days (always keeps >= 1)."""
    if not job.timestamp or job.mode == "mirror":
        return []
    if job.keep_last <= 0 and job.max_age_days <= 0:
        return []

    snapshots = discover_timestamped_snapshots(job)
    if len(snapshots) <= 1:
        return []

    now = now or datetime.now()
    cutoff = now - timedelta(days=job.max_age_days) if job.max_age_days > 0 else None

    keep_indices: set[int] = {0}  # Always keep newest snapshot
    if keep_path is not None:
        for idx, snap in enumerate(snapshots):
            if _same_path(snap.path, keep_path):
                keep_indices.add(idx)

    to_delete: list[SnapshotInfo] = []
    for idx, snap in enumerate(snapshots):
        if idx in keep_indices:
            continue
        exceeds_count = job.keep_last > 0 and idx >= job.keep_last
        exceeds_age = cutoff is not None and snap.timestamp < cutoff
        if exceeds_count or exceeds_age:
            to_delete.append(snap)
    return to_delete


def apply_retention(
    job: JobConfig,
    keep_path: Path | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> list[SnapshotInfo]:
    """Prune expired snapshots (or return the list without deleting when dry_run=True)."""
    to_delete = plan_retention(job, keep_path=keep_path, now=now)
    if dry_run:
        return to_delete
    deleted: list[SnapshotInfo] = []
    for snap in to_delete:
        try:
            if snap.kind == "zip":
                snap.path.unlink()
            else:
                shutil.rmtree(snap.path)
            deleted.append(snap)
        except OSError:
            pass
    return deleted
