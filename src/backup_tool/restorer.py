"""Snapshot listing, archive inspection, and safe full or partial restore."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
import time
from typing import Any
import zipfile
import zlib

from backup_tool.archiver import check_dst_writable
from backup_tool.config import ConfigError, JobConfig, load_jobs_from_toml_for_restore
from backup_tool.console import Console, format_bytes
from backup_tool.manifest import (
    MIRROR_MARKER_NAME,
    ROOT_CONFIG_COPY_NAME,
    ROOT_MANIFEST_NAME,
    SNAPSHOT_MANIFEST_NAME,
    SNAPSHOT_METADATA_FILES,
    check_manifest_schema,
    job_from_root_manifest,
    list_manifest_jobs,
    parse_source_metas,
    read_root_manifest,
    read_snapshot_manifest,
)
from backup_tool.matcher import SourceMeta, filter_restore_paths
from backup_tool.retention import SnapshotInfo, discover_timestamped_snapshots

_CHUNK_SIZE = 1024 * 1024  # 1 MB
_COLLISION_SUFFIX_RE = re.compile(r"_(\d+)\.zip$", re.IGNORECASE)


class RestoreError(RuntimeError):
    """Raised when a restore operation cannot proceed safely."""


@dataclass(slots=True)
class RestoreOptions:
    snapshot: str | None = None
    includes: list[str] | None = None
    excludes: list[str] | None = None
    to_dir: Path | None = None
    in_place: bool = False
    overwrite: bool = False
    dry_run: bool = False
    verify: bool = True


@dataclass(slots=True)
class ArchiveEntry:
    raw_name: str
    rel_posix: str
    size: int
    mtime: float


@dataclass(slots=True)
class RestoreResult:
    snapshot: SnapshotInfo
    restored: int
    skipped: int
    failed: int
    total_bytes: int
    duration: float


@dataclass(slots=True)
class StandaloneSource:
    kind: str  # "zip" | "snapshot_dir" | "job_dir" | "backup_root"
    job: JobConfig | None
    snapshots: list[SnapshotInfo]
    fallback_sources: list[SourceMeta]
    warnings: list[str]
    root_jobs: list[dict[str, Any]]


def _dir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        is_root = Path(root) == path
        for fname in files:
            if is_root and fname in SNAPSHOT_METADATA_FILES:
                continue
            try:
                total += os.path.getsize(os.path.join(root, fname))
            except OSError:
                pass
    return total


def list_job_snapshots(job: JobConfig) -> list[SnapshotInfo]:
    """List all available snapshots for a job (zip, timestamped copy, or non-timestamped/mirror)."""
    if not job.dst.is_dir():
        return []

    if job.mode == "zip":
        if job.timestamp:
            snaps = discover_timestamped_snapshots(job)
            # Also include non-timestamped <job.name>.zip if present
            plain = job.dst / f"{job.name}.zip"
            if plain.is_file() and all(s.path != plain for s in snaps):
                st = plain.stat()
                snaps.append(
                    SnapshotInfo(
                        name=plain.name,
                        path=plain,
                        kind="zip",
                        timestamp=datetime.fromtimestamp(st.st_mtime),
                        collision_index=0,
                        size_bytes=st.st_size,
                    )
                )
            return snaps
        plain = job.dst / f"{job.name}.zip"
        if not plain.is_file():
            return []
        st = plain.stat()
        return [
            SnapshotInfo(
                name=plain.name,
                path=plain,
                kind="zip",
                timestamp=datetime.fromtimestamp(st.st_mtime),
                collision_index=0,
                size_bytes=st.st_size,
            )
        ]

    if job.mode == "copy" and job.timestamp:
        return discover_timestamped_snapshots(job)

    # Non-timestamped copy or mirror folder
    entries = [p for p in job.dst.iterdir() if p.name not in SNAPSHOT_METADATA_FILES]
    if not entries:
        return []
    st = job.dst.stat()
    return [
        SnapshotInfo(
            name=job.dst.name,
            path=job.dst,
            kind="dir",
            timestamp=datetime.fromtimestamp(st.st_mtime),
            collision_index=0,
            size_bytes=_dir_size(job.dst),
        )
    ]


def select_snapshot(snapshots: list[SnapshotInfo], selector: str | None) -> SnapshotInfo:
    if not snapshots:
        raise RestoreError("No snapshots found for this job.")
    if not selector:
        return snapshots[0]

    sel = selector.strip()
    if sel.isdigit():
        idx = int(sel)
        if 1 <= idx <= len(snapshots):
            return snapshots[idx - 1]
        raise RestoreError(
            f"Snapshot index {idx} is out of range (available: 1..{len(snapshots)})."
        )

    sel_low = sel.lower()
    exact = [s for s in snapshots if s.name.lower() == sel_low]
    if exact:
        return exact[0]

    partial = [s for s in snapshots if sel_low in s.name.lower()]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        names = ", ".join(s.name for s in partial[:5])
        raise RestoreError(f"Snapshot selector '{selector}' is ambiguous ({names}).")
    raise RestoreError(f"No snapshot matches selector '{selector}'.")


def _parse_zip_metadata_with_warnings(zf: zipfile.ZipFile) -> tuple[dict[str, Any], list[str]]:
    if not zf.comment:
        return {}, []
    try:
        data = json.loads(zf.comment.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}, []
    if not isinstance(data, dict) or data.get("tool") != "backup_tool":
        return {}, []
    try:
        warnings = check_manifest_schema(data, str(zf.filename or "zip comment"))
    except ValueError as exc:
        raise RestoreError(str(exc)) from exc
    return data, warnings


def _parse_zip_metadata(zf: zipfile.ZipFile) -> dict[str, Any]:
    meta, _warnings = _parse_zip_metadata_with_warnings(zf)
    return meta


def _strip_wrap_root(raw_name: str, job_name: str, wrap_root: bool) -> str:
    norm = raw_name.replace("\\", "/").lstrip("/")
    if wrap_root:
        prefix = f"{job_name}/"
        if norm.lower().startswith(prefix.lower()) if os.name == "nt" else norm.startswith(prefix):
            return norm[len(prefix) :]
    return norm


def _read_zip_entries(
    zf: zipfile.ZipFile,
    job: JobConfig,
    warnings_out: list[str] | None = None,
) -> tuple[list[ArchiveEntry], list[SourceMeta]]:
    meta, warnings = _parse_zip_metadata_with_warnings(zf)
    if warnings_out is not None:
        warnings_out.extend(warnings)
    file_infos = [info for info in zf.infolist() if not info.is_dir()]
    if "wrap_root" in meta:
        wrap_root = bool(meta["wrap_root"])
        meta_job_name = str(meta.get("job", job.name))
    else:
        meta_job_name = job.name
        prefix = f"{job.name}/"
        wrap_root = bool(file_infos) and all(
            (i.filename.replace("\\", "/").lower().startswith(prefix.lower()) if os.name == "nt" else i.filename.replace("\\", "/").startswith(prefix))
            for i in file_infos
        )

    entries: list[ArchiveEntry] = []
    fallback_mtime = 0.0
    if zf.filename:
        try:
            fallback_mtime = os.path.getmtime(zf.filename)
        except OSError:
            fallback_mtime = 0.0
    for info in file_infos:
        rel = _strip_wrap_root(info.filename, meta_job_name, wrap_root)
        try:
            mtime = datetime(*info.date_time).timestamp()
        except ValueError:
            mtime = fallback_mtime
        entries.append(
            ArchiveEntry(
                raw_name=info.filename,
                rel_posix=rel,
                size=info.file_size,
                mtime=mtime,
            )
        )
    entries.sort(key=lambda e: e.rel_posix)

    sources = parse_source_metas(meta.get("sources"))
    return entries, sources


def _read_dir_entries(snap_dir: Path) -> list[ArchiveEntry]:
    entries: list[ArchiveEntry] = []
    for root, _dirs, files in os.walk(snap_dir):
        root_path = Path(root)
        is_root = root_path == snap_dir
        for fname in sorted(files):
            if is_root and fname in SNAPSHOT_METADATA_FILES:
                continue
            fpath = root_path / fname
            rel = fpath.relative_to(snap_dir).as_posix()
            st = fpath.stat()
            entries.append(
                ArchiveEntry(raw_name=rel, rel_posix=rel, size=st.st_size, mtime=st.st_mtime)
            )
    entries.sort(key=lambda e: e.rel_posix)
    return entries


def list_snapshot_files(job: JobConfig, snapshot: SnapshotInfo) -> list[ArchiveEntry]:
    """Return normalized file entries inside a snapshot."""
    if snapshot.kind == "zip":
        with zipfile.ZipFile(snapshot.path, "r") as zf:
            entries, _ = _read_zip_entries(zf, job)
            return entries
    return _read_dir_entries(snapshot.path)


def _validate_safe_rel_path(rel_posix: str) -> PurePosixPath:
    if not rel_posix or rel_posix.startswith("/") or rel_posix.startswith("\\"):
        raise RestoreError(f"Unsafe absolute path in archive: '{rel_posix}'")
    if len(rel_posix) >= 2 and rel_posix[1] == ":" and rel_posix[0].isalpha():
        raise RestoreError(f"Unsafe drive-qualified path in archive: '{rel_posix}'")
    pure = PurePosixPath(rel_posix.replace("\\", "/"))
    if any(part == ".." for part in pure.parts):
        raise RestoreError(f"Unsafe path traversal entry in archive: '{rel_posix}'")
    return pure


def _safe_join(root: Path, rel_posix: str) -> Path:
    pure = _validate_safe_rel_path(rel_posix)
    root_resolved = Path(os.path.normpath(os.path.abspath(str(root))))
    target = Path(os.path.normpath(os.path.abspath(str(root_resolved.joinpath(*pure.parts)))))
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise RestoreError(
            f"Zip-slip guard blocked '{rel_posix}' (escapes '{root_resolved}')."
        ) from exc
    return target


def _fallback_source_metas(job: JobConfig, entries: list[ArchiveEntry]) -> list[SourceMeta]:
    multi = len(job.sources) > 1
    metas: list[SourceMeta] = []
    for src in job.sources:
        if src.exists():
            kind = "file" if src.is_file() else "dir"
        elif not multi and len(entries) == 1 and entries[0].rel_posix == src.name:
            kind = "file"
        else:
            kind = "dir"
        metas.append(SourceMeta(path=str(src), kind=kind, prefix=src.name if multi else ""))
    return metas


def _resolve_in_place_target(rel_posix: str, sources: list[SourceMeta]) -> tuple[Path, Path]:
    """Return (target_file_path, target_root_dir) for --in-place restore."""
    _validate_safe_rel_path(rel_posix)
    if len(sources) == 1:
        sm = sources[0]
        src_path = Path(sm.path)
        if sm.kind == "file":
            return src_path, src_path.parent
        return _safe_join(src_path, rel_posix), src_path

    rel_cmp = rel_posix.lower() if os.name == "nt" else rel_posix
    for sm in sources:
        pref = sm.prefix.lower() if os.name == "nt" else sm.prefix
        src_path = Path(sm.path)
        if sm.kind == "file" and rel_cmp == pref:
            return src_path, src_path.parent
        if sm.kind == "dir" and rel_cmp.startswith(pref + "/"):
            sub_rel = rel_posix[len(sm.prefix) + 1 :]
            return _safe_join(src_path, sub_rel), src_path

    raise RestoreError(
        f"Cannot map archive entry '{rel_posix}' back to any configured source path "
        f"for --in-place restore. Use --to <folder> instead."
    )


def _same_path_key(path: Path) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(path))))


def _safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def merge_snapshots(
    primary: list[SnapshotInfo], secondary: list[SnapshotInfo]
) -> list[SnapshotInfo]:
    """Union two SnapshotInfo lists, deduplicating by path and sorting newest-first."""
    by_key: dict[str, SnapshotInfo] = {}
    for snap in (*secondary, *primary):
        by_key[_same_path_key(snap.path)] = snap
    return sorted(
        by_key.values(),
        key=lambda s: (s.timestamp, s.collision_index, _safe_mtime(s.path)),
        reverse=True,
    )


def _synthetic_job(
    name: str,
    dst: Path,
    mode: str,
    wrap_root: bool,
    sources: list[SourceMeta],
    timestamp: bool = True,
) -> JobConfig:
    return JobConfig(
        name=name,
        sources=[Path(s.path) for s in sources],
        dst=dst,
        mode=mode,
        timestamp=timestamp,
        timestamp_format="%Y-%m-%d_%H-%M-%S",
        compression_level=6,
        wrap_root=wrap_root,
        keep_last=0,
        max_age_days=0,
        skip_if_unchanged=True,
        change_detection="mtime",
        on_locked="warn",
        follow_symlinks=False,
        staging_dir=Path(tempfile.gettempdir()) / "backup_tool",
        ignore=[],
        enabled=True,
    )


def _parse_created_dt(value: Any, fallback_path: Path) -> datetime:
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    return datetime.fromtimestamp(_safe_mtime(fallback_path))


def _infer_zip_collision_index(name: str) -> int:
    m = _COLLISION_SUFFIX_RE.search(name)
    return int(m.group(1)) if m else 0


def _read_dir_marker_if_valid(dir_path: Path) -> dict[str, Any]:
    marker_path = dir_path / MIRROR_MARKER_NAME
    if not marker_path.is_file():
        return {}
    try:
        data = json.loads(marker_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("tool") == "backup_tool":
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _discover_job_dir_snapshots(
    job_dir: Path,
) -> tuple[list[SnapshotInfo], str, str, bool, list[SourceMeta], list[str]]:
    """Detect whether job_dir holds backup_tool zip archives or snapshot subdirectories."""
    snaps: list[SnapshotInfo] = []
    warnings: list[str] = []
    job_name = job_dir.name
    mode = "zip"
    wrap_root = True
    fallback_sources: list[SourceMeta] = []
    found_zip = False
    found_dir = False

    for child in sorted(job_dir.iterdir(), key=lambda p: p.name):
        if child.is_file() and child.suffix.lower() == ".zip":
            try:
                with zipfile.ZipFile(child, "r") as zf:
                    meta, w = _parse_zip_metadata_with_warnings(zf)
            except (OSError, zipfile.BadZipFile):
                continue
            if not meta:
                continue
            warnings.extend(w)
            found_zip = True
            if meta.get("job"):
                job_name = str(meta["job"])
            if "wrap_root" in meta:
                wrap_root = bool(meta["wrap_root"])
            parsed_src = parse_source_metas(meta.get("sources"))
            if parsed_src:
                fallback_sources = parsed_src
            st = child.stat()
            snaps.append(
                SnapshotInfo(
                    name=child.name,
                    path=child,
                    kind="zip",
                    timestamp=_parse_created_dt(meta.get("created_at"), child),
                    collision_index=_infer_zip_collision_index(child.name),
                    size_bytes=st.st_size,
                )
            )
        elif child.is_dir():
            manifest_path = child / SNAPSHOT_MANIFEST_NAME
            if not manifest_path.is_file():
                continue
            try:
                meta, w = read_snapshot_manifest(child)
            except ValueError as exc:
                raise RestoreError(str(exc)) from exc
            if not meta:
                continue
            warnings.extend(w)
            found_dir = True
            if meta.get("job"):
                job_name = str(meta["job"])
            if meta.get("mode") in ("copy", "mirror"):
                mode = str(meta["mode"])
            if "wrap_root" in meta:
                wrap_root = bool(meta["wrap_root"])
            parsed_src = parse_source_metas(meta.get("sources"))
            if parsed_src:
                fallback_sources = parsed_src
            snaps.append(
                SnapshotInfo(
                    name=child.name,
                    path=child,
                    kind="dir",
                    timestamp=_parse_created_dt(meta.get("created_at"), child),
                    collision_index=0,
                    size_bytes=_dir_size(child),
                )
            )

    if found_dir and not found_zip and mode == "zip":
        mode = "copy"
    snaps.sort(
        key=lambda s: (s.timestamp, s.collision_index, _safe_mtime(s.path)),
        reverse=True,
    )
    return snaps, job_name, mode, wrap_root, fallback_sources, warnings


def resolve_standalone_source(
    from_path: Path, job_name: str | None = None
) -> StandaloneSource:
    """Inspect a --from target using 5-level precedence without requiring local backup.toml."""
    resolved = Path(os.path.normpath(os.path.abspath(str(from_path))))
    if not resolved.exists():
        raise RestoreError(f"Restore source path does not exist: '{resolved}'")

    # Level 1: Single .zip archive
    if resolved.is_file():
        try:
            with zipfile.ZipFile(resolved, "r") as zf:
                meta, warnings = _parse_zip_metadata_with_warnings(zf)
        except (OSError, zipfile.BadZipFile) as exc:
            raise RestoreError(f"Cannot open zip archive '{resolved}': {exc}") from exc
        embedded_job = str(meta.get("job")) if meta.get("job") else resolved.stem
        wrap_root = bool(meta.get("wrap_root", True))
        sources = parse_source_metas(meta.get("sources"))
        if job_name and job_name.lower() != embedded_job.lower():
            warnings.append(
                f"Archive '{resolved.name}' belongs to job '{embedded_job}', "
                f"not '{job_name}'."
            )
        job = _synthetic_job(
            name=embedded_job,
            dst=resolved.parent,
            mode="zip",
            wrap_root=wrap_root,
            sources=sources,
            timestamp=False,
        )
        snap = SnapshotInfo(
            name=resolved.name,
            path=resolved,
            kind="zip",
            timestamp=_parse_created_dt(meta.get("created_at"), resolved),
            collision_index=0,
            size_bytes=resolved.stat().st_size,
        )
        return StandaloneSource(
            kind="zip",
            job=job,
            snapshots=[snap],
            fallback_sources=sources,
            warnings=warnings,
            root_jobs=[],
        )

    # Level 2: Backup root containing backup_manifest.json
    root_manifest_path = resolved / ROOT_MANIFEST_NAME
    if root_manifest_path.is_file():
        try:
            manifest, warnings = read_root_manifest(resolved)
        except ValueError as exc:
            raise RestoreError(str(exc)) from exc
        except (OSError, json.JSONDecodeError):
            manifest, warnings = {}, []
        if manifest:
            root_jobs = list_manifest_jobs(manifest)
            if not job_name:
                return StandaloneSource(
                    kind="backup_root",
                    job=None,
                    snapshots=[],
                    fallback_sources=[],
                    warnings=warnings,
                    root_jobs=root_jobs,
                )
            try:
                job, manifest_snaps, fallback_sources = job_from_root_manifest(
                    resolved, manifest, job_name
                )
            except ValueError as exc:
                raise RestoreError(str(exc)) from exc
            disk_snaps = list_job_snapshots(job)
            merged = merge_snapshots(manifest_snaps, disk_snaps)
            return StandaloneSource(
                kind="backup_root",
                job=job,
                snapshots=merged,
                fallback_sources=fallback_sources,
                warnings=warnings,
                root_jobs=root_jobs,
            )

    # Level 3: Single directory snapshot (.backup_manifest.json or .backup_tool_mirror)
    try:
        snap_meta, snap_warnings = read_snapshot_manifest(resolved)
    except ValueError as exc:
        raise RestoreError(str(exc)) from exc
    marker_meta = _read_dir_marker_if_valid(resolved)
    if snap_meta or marker_meta:
        meta = snap_meta or marker_meta
        embedded_job = str(meta.get("job")) if meta.get("job") else resolved.name
        mode = "mirror" if marker_meta or meta.get("mode") == "mirror" else "copy"
        wrap_root = bool(meta.get("wrap_root", True))
        sources = parse_source_metas(meta.get("sources"))
        warnings = list(snap_warnings)
        if job_name and job_name.lower() != embedded_job.lower():
            warnings.append(
                f"Snapshot '{resolved.name}' belongs to job '{embedded_job}', "
                f"not '{job_name}'."
            )
        job = _synthetic_job(
            name=embedded_job,
            dst=resolved,
            mode=mode,
            wrap_root=wrap_root,
            sources=sources,
            timestamp=False,
        )
        snap = SnapshotInfo(
            name=resolved.name,
            path=resolved,
            kind="dir",
            timestamp=_parse_created_dt(meta.get("created_at"), resolved),
            collision_index=0,
            size_bytes=_dir_size(resolved),
        )
        return StandaloneSource(
            kind="snapshot_dir",
            job=job,
            snapshots=[snap],
            fallback_sources=sources,
            warnings=warnings,
            root_jobs=[],
        )

    # Level 4: Job folder containing multiple backup_tool zip archives or snapshot subdirs
    dir_snaps, inferred_job, inferred_mode, inferred_wrap, inferred_sources, dir_warnings = (
        _discover_job_dir_snapshots(resolved)
    )
    if dir_snaps:
        warnings = list(dir_warnings)
        if job_name and job_name.lower() != inferred_job.lower():
            warnings.append(
                f"Folder '{resolved.name}' contains snapshots for job '{inferred_job}', "
                f"not '{job_name}'."
            )
        job = _synthetic_job(
            name=inferred_job,
            dst=resolved,
            mode=inferred_mode,
            wrap_root=inferred_wrap,
            sources=inferred_sources,
            timestamp=True,
        )
        return StandaloneSource(
            kind="job_dir",
            job=job,
            snapshots=dir_snaps,
            fallback_sources=inferred_sources,
            warnings=warnings,
            root_jobs=[],
        )

    # Level 5: Backup root fallback containing backup.toml (without backup_manifest.json)
    root_toml = resolved / ROOT_CONFIG_COPY_NAME
    if root_toml.is_file():
        try:
            toml_jobs, toml_warnings = load_jobs_from_toml_for_restore(root_toml, resolved)
        except ConfigError as exc:
            if "requires backup_tool config version" in str(exc):
                raise RestoreError(str(exc)) from exc
            toml_jobs, toml_warnings = [], []
        if toml_jobs:
            root_jobs = []
            for tj in toml_jobs:
                snaps = list_job_snapshots(tj)
                last_at = snaps[0].timestamp.isoformat(timespec="seconds") if snaps else "-"
                root_jobs.append(
                    {
                        "name": tj.name,
                        "mode": tj.mode,
                        "snapshot_count": len(snaps),
                        "last_backup_at": last_at,
                    }
                )
            if not job_name:
                return StandaloneSource(
                    kind="backup_root",
                    job=None,
                    snapshots=[],
                    fallback_sources=[],
                    warnings=toml_warnings,
                    root_jobs=root_jobs,
                )
            matches = [j for j in toml_jobs if j.name.lower() == job_name.lower()]
            if not matches:
                available = ", ".join(j.name for j in toml_jobs)
                raise RestoreError(
                    f"Job '{job_name}' not found in '{root_toml}' (available: {available})."
                )
            chosen = matches[0]
            return StandaloneSource(
                kind="backup_root",
                job=chosen,
                snapshots=list_job_snapshots(chosen),
                fallback_sources=_fallback_source_metas(chosen, []),
                warnings=toml_warnings,
                root_jobs=root_jobs,
            )

    # Level 6: Plain directory snapshot fallback
    job = _synthetic_job(
        name=job_name or resolved.name,
        dst=resolved,
        mode="copy",
        wrap_root=False,
        sources=[],
        timestamp=False,
    )
    snap = SnapshotInfo(
        name=resolved.name,
        path=resolved,
        kind="dir",
        timestamp=datetime.fromtimestamp(_safe_mtime(resolved)),
        collision_index=0,
        size_bytes=_dir_size(resolved),
    )
    return StandaloneSource(
        kind="snapshot_dir",
        job=job,
        snapshots=[snap],
        fallback_sources=[],
        warnings=[],
        root_jobs=[],
    )


def restore_snapshot(
    job: JobConfig,
    snapshot: SnapshotInfo,
    options: RestoreOptions,
    console: Console,
    *,
    fallback_sources: list[SourceMeta] | None = None,
) -> RestoreResult:
    """Restore a specific resolved SnapshotInfo to --to <dir> or --in-place."""
    if not options.to_dir and not options.in_place:
        raise RestoreError("Specify either --to <directory> or --in-place.")
    if options.to_dir and options.in_place:
        raise RestoreError("Choose either --to <directory> or --in-place, not both.")

    mode_label = "DRY-RUN" if options.dry_run else "RESTORE"
    target_desc = "original src (--in-place)" if options.in_place else str(options.to_dir)
    console.banner(
        f"[{mode_label}] {job.name}",
        f"{snapshot.path} -> {target_desc}",
    )

    start_time = time.monotonic()
    zf: zipfile.ZipFile | None = None
    meta_warnings: list[str] = []
    try:
        if snapshot.kind == "zip":
            try:
                zf = zipfile.ZipFile(snapshot.path, "r")
            except (OSError, zipfile.BadZipFile) as exc:
                raise RestoreError(f"Cannot open zip archive '{snapshot.path}': {exc}") from exc
            if options.verify:
                console.info(f"Verifying archive integrity: {snapshot.name} ...")
                try:
                    bad_member = zf.testzip()
                except (zipfile.BadZipFile, zlib.error, OSError) as exc:
                    raise RestoreError(
                        f"Archive CRC integrity check failed in '{snapshot.path}': {exc}"
                    ) from exc
                if bad_member is not None:
                    raise RestoreError(
                        f"Archive CRC integrity check failed on member '{bad_member}' "
                        f"in '{snapshot.path}'."
                    )
            entries, meta_sources = _read_zip_entries(zf, job, warnings_out=meta_warnings)
        else:
            try:
                dir_meta, meta_warnings = read_snapshot_manifest(snapshot.path)
            except ValueError as exc:
                raise RestoreError(str(exc)) from exc
            entries = _read_dir_entries(snapshot.path)
            meta_sources = parse_source_metas(dir_meta.get("sources"))

        for warning in meta_warnings:
            console.warn(warning)

        all_paths = [e.rel_posix for e in entries]
        if options.includes or options.excludes:
            kept = set(filter_restore_paths(all_paths, options.includes, options.excludes))
            selected = [e for e in entries if e.rel_posix in kept]
            if not selected:
                raise RestoreError(
                    f"No files in snapshot '{snapshot.name}' matched the provided "
                    f"--include/--exclude filters."
                )
        else:
            selected = entries

        if meta_sources:
            sources = meta_sources
        elif fallback_sources:
            sources = fallback_sources
        else:
            sources = _fallback_source_metas(job, entries)

        if options.in_place and not sources:
            raise RestoreError(
                "No source path metadata found for this snapshot. Use --to <folder> instead."
            )

        # Precompute and validate ALL destination paths before writing a single byte
        plan: list[tuple[ArchiveEntry, Path]] = []
        write_roots: set[Path] = set()
        for entry in selected:
            if options.in_place:
                dest_file, root_dir = _resolve_in_place_target(entry.rel_posix, sources)
            else:
                assert options.to_dir is not None
                root_dir = Path(os.path.abspath(str(options.to_dir)))
                dest_file = _safe_join(root_dir, entry.rel_posix)
            plan.append((entry, dest_file))
            write_roots.add(root_dir)

        if not options.dry_run:
            for root_dir in sorted(write_roots):
                check_dst_writable(root_dir)

        total_bytes = sum(e.size for e, _ in plan)
        total_files = len(plan)
        restored = 0
        skipped = 0
        failed = 0
        bytes_done = 0

        for idx, (entry, dest_file) in enumerate(plan, start=1):
            if dest_file.exists() and not options.overwrite:
                skipped += 1
                bytes_done += entry.size
                console.log_item("!", entry.rel_posix, "exists, skipped (use --overwrite)", color="yellow", level="SKIP")
                console.update_progress(idx, total_files, bytes_done, total_bytes)
                continue

            if options.dry_run:
                restored += 1
                bytes_done += entry.size
                action = "would overwrite" if dest_file.exists() else "would restore"
                console.log_item(
                    "+", entry.rel_posix, f"{action} -> {dest_file}", color="blue", level="DRY-RUN"
                )
                continue

            dest_file.parent.mkdir(parents=True, exist_ok=True)
            try:
                if snapshot.kind == "zip":
                    assert zf is not None
                    with zf.open(entry.raw_name, "r") as fin, dest_file.open("wb") as fout:
                        while True:
                            chunk = fin.read(_CHUNK_SIZE)
                            if not chunk:
                                break
                            fout.write(chunk)
                            bytes_done += len(chunk)
                            elapsed = max(0.001, time.monotonic() - start_time)
                            console.update_progress(
                                restored + skipped + failed,
                                total_files,
                                bytes_done,
                                total_bytes,
                                speed_bps=bytes_done / elapsed,
                            )
                else:
                    src_file = snapshot.path / Path(*entry.rel_posix.split("/"))
                    shutil.copy2(src_file, dest_file)
                    bytes_done += entry.size

                try:
                    os.utime(dest_file, (entry.mtime, entry.mtime))
                except OSError:
                    pass

                restored += 1
                console.log_item("+", entry.rel_posix, format_bytes(entry.size), color="green", level="FILE")
            except OSError as exc:
                failed += 1
                console.log_item("x", entry.rel_posix, f"failed: {exc}", color="red", level="ERROR")

            elapsed = max(0.001, time.monotonic() - start_time)
            console.update_progress(
                idx, total_files, bytes_done, total_bytes, speed_bps=bytes_done / elapsed
            )
    finally:
        console.finish_progress()
        if zf is not None:
            zf.close()

    duration = time.monotonic() - start_time
    console.print_restore_summary(
        job_name=job.name,
        snapshot_name=snapshot.name,
        restored=restored,
        skipped=skipped,
        failed=failed,
        total_bytes=total_bytes,
        duration=duration,
        dry_run=options.dry_run,
    )
    return RestoreResult(
        snapshot=snapshot,
        restored=restored,
        skipped=skipped,
        failed=failed,
        total_bytes=total_bytes,
        duration=duration,
    )


def restore_job(job: JobConfig, options: RestoreOptions, console: Console) -> RestoreResult:
    """Restore a full or filtered snapshot to --to <dir> or --in-place."""
    if not options.to_dir and not options.in_place:
        raise RestoreError("Specify either --to <directory> or --in-place.")
    if options.to_dir and options.in_place:
        raise RestoreError("Choose either --to <directory> or --in-place, not both.")

    snapshots = list_job_snapshots(job)
    snapshot = select_snapshot(snapshots, options.snapshot)
    return restore_snapshot(job, snapshot, options, console)
