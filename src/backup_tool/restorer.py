"""Snapshot listing, archive inspection, and safe full or partial restore."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import time
import zipfile

from backup_tool.archiver import MIRROR_MARKER_NAME, check_dst_writable
from backup_tool.config import JobConfig
from backup_tool.console import Console, format_bytes
from backup_tool.matcher import SourceMeta, filter_restore_paths
from backup_tool.retention import SnapshotInfo, discover_timestamped_snapshots

_CHUNK_SIZE = 1024 * 1024  # 1 MB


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


def _dir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for fname in files:
            if fname == MIRROR_MARKER_NAME and Path(root) == path:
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
    entries = [p for p in job.dst.iterdir() if p.name != MIRROR_MARKER_NAME]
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


def _parse_zip_metadata(zf: zipfile.ZipFile) -> dict:
    if not zf.comment:
        return {}
    try:
        data = json.loads(zf.comment.decode("utf-8"))
        if isinstance(data, dict) and data.get("tool") == "backup_tool":
            return data
    except (UnicodeDecodeError, json.JSONDecodeError):
        pass
    return {}


def _strip_wrap_root(raw_name: str, job_name: str, wrap_root: bool) -> str:
    norm = raw_name.replace("\\", "/").lstrip("/")
    if wrap_root:
        prefix = f"{job_name}/"
        if norm.lower().startswith(prefix.lower()) if os.name == "nt" else norm.startswith(prefix):
            return norm[len(prefix) :]
    return norm


def _read_zip_entries(
    zf: zipfile.ZipFile, job: JobConfig
) -> tuple[list[ArchiveEntry], list[SourceMeta]]:
    meta = _parse_zip_metadata(zf)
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

    sources: list[SourceMeta] = []
    raw_sources = meta.get("sources")
    if isinstance(raw_sources, list):
        for s in raw_sources:
            if isinstance(s, dict) and "path" in s and "kind" in s:
                sources.append(
                    SourceMeta(
                        path=str(s["path"]),
                        kind=str(s["kind"]),
                        prefix=str(s.get("prefix", "")),
                    )
                )
    return entries, sources


def _read_dir_entries(snap_dir: Path) -> list[ArchiveEntry]:
    entries: list[ArchiveEntry] = []
    for root, _dirs, files in os.walk(snap_dir):
        root_path = Path(root)
        for fname in sorted(files):
            fpath = root_path / fname
            rel = fpath.relative_to(snap_dir).as_posix()
            if rel == MIRROR_MARKER_NAME:
                continue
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


def restore_job(job: JobConfig, options: RestoreOptions, console: Console) -> RestoreResult:
    """Restore a full or filtered snapshot to --to <dir> or --in-place."""
    if not options.to_dir and not options.in_place:
        raise RestoreError("Specify either --to <directory> or --in-place.")
    if options.to_dir and options.in_place:
        raise RestoreError("Choose either --to <directory> or --in-place, not both.")

    snapshots = list_job_snapshots(job)
    snapshot = select_snapshot(snapshots, options.snapshot)

    mode_label = "DRY-RUN" if options.dry_run else "RESTORE"
    target_desc = "original src (--in-place)" if options.in_place else str(options.to_dir)
    console.banner(
        f"[{mode_label}] {job.name}",
        f"{snapshot.path} -> {target_desc}",
    )

    start_time = time.monotonic()
    zf: zipfile.ZipFile | None = None
    try:
        if snapshot.kind == "zip":
            try:
                zf = zipfile.ZipFile(snapshot.path, "r")
            except (OSError, zipfile.BadZipFile) as exc:
                raise RestoreError(f"Cannot open zip archive '{snapshot.path}': {exc}") from exc
            if options.verify:
                console.info(f"Verifying archive integrity: {snapshot.name} ...")
                bad_member = zf.testzip()
                if bad_member is not None:
                    raise RestoreError(
                        f"Archive CRC integrity check failed on member '{bad_member}' "
                        f"in '{snapshot.path}'."
                    )
            entries, meta_sources = _read_zip_entries(zf, job)
        else:
            entries = _read_dir_entries(snapshot.path)
            meta_sources = []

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

        sources = meta_sources if meta_sources else _fallback_source_metas(job, entries)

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
